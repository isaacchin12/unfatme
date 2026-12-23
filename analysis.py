"""The bot and Mini App share one quota and one cache of unedited drafts."""

import asyncio
from dataclasses import asdict, dataclass, field
from hashlib import sha256
import json
import logging

import anyio

import calorie_pipeline as pipeline
import consumption_tracker as tracker
import model_usage


def reserve_typed_resolution(user_id: int, channel: str, db_path: str) -> bool:
    if not pipeline.OPENROUTER_KEY or tracker.analyses_exhausted(user_id, db_path=db_path):
        return False
    slot = tracker.consume_analysis_slot(
        user_id, db_path=db_path, channel=channel, model=pipeline.MATCH_MODEL,
    )
    return slot["allowed"]


@dataclass
class Analysis:
    user_id: int
    channel: str
    db_path: str
    images: list[tuple[bytes, str]] | None = field(default=None, repr=False)
    text: str | None = field(default=None, repr=False)
    cache_key: str | None = field(init=False, default=None)
    cached: pipeline.MealEstimate | None = field(init=False, default=None)
    _draft: dict | None = field(init=False, default=None)

    def prepare(self) -> dict:
        """Check for a hit before reserving a slot, including before streaming."""
        if self.images:
            # Album detection is joint. Order matters for each item's photo_index.
            self.cache_key = ",".join(sha256(data).hexdigest() for data, _ in self.images)
        slot = tracker.consume_analysis_slot(
            self.user_id, db_path=self.db_path, channel=self.channel,
            cache_key=self.cache_key, model=self.model,
        )
        if "cached" in slot:
            draft = slot["cached"]
            self.cached = pipeline.MealEstimate(
                items=[pipeline.ResolvedItem(**item) for item in draft["items"]],
                notes=draft["notes"],
            )
        return slot

    @property
    def model(self) -> str:
        return pipeline.VISION_MODEL if self.images else pipeline.MATCH_MODEL

    @model_usage.capture()
    def run(self) -> pipeline.MealEstimate:
        if self.cached is not None:
            return self.cached
        try:
            if not self.images:
                draft = pipeline.estimate_from_text(self.text, self.db_path)
            elif len(self.images) == 1:
                draft = pipeline.estimate_from_image_auto(*self.images[0], self.db_path)
            else:
                draft = pipeline.estimate_from_images(self.images, self.db_path)
        except Exception:
            self._finish("analysis_failed")
            raise
        if draft.items and (self.images or self.channel == "miniapp"):
            # Freeze the model result before preference bias or user corrections.
            self._draft = asdict(draft)
            if not self.images:
                text_draft = json.dumps([self.text, self._draft]).encode()
                self.cache_key = f"text:{sha256(text_draft).hexdigest()}"
        self._finish("analysis_completed")
        return draft

    def _finish(self, action: str) -> None:
        tracker.record_action(
            self.user_id, self.channel, action, self.db_path,
            image_hash=self.cache_key if self.images else None, model=self.model,
        )

    async def settle(self, refund: bool) -> None:
        """Refund the reserved slot or publish the delivered draft."""
        if self.cached is not None:
            return
        with anyio.CancelScope(shield=True):
            try:
                if refund:
                    await asyncio.to_thread(
                        tracker.refund_analysis_slot, self.user_id, db_path=self.db_path
                    )
                elif self._draft is not None:
                    await asyncio.to_thread(self._store_draft)
            except Exception:
                logging.exception("Failed to settle analysis for user=%d", self.user_id)

    def _store_draft(self) -> None:
        conn = tracker.connect(self.db_path)
        try:
            conn.execute(
                "INSERT OR IGNORE INTO analysis_cache (user_id, image_hash, result_json) "
                "VALUES (?, ?, ?)",
                (self.user_id, self.cache_key, json.dumps(self._draft)),
            )
            conn.commit()
        finally:
            conn.close()
