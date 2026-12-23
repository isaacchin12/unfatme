import { useEffect, useState, type FormEvent } from "react";
import { api } from "../api/client";
import GoalFields from "../components/GoalFields";
import { useDraft } from "../context/draft";
import { useNav } from "../context/nav";
import { useBackButton } from "../hooks/useBackButton";
import { readGoalTargets } from "../lib/goalTargets";
import type { Goals } from "../types/api";

export default function GoalsEditScreen() {
  const { pop, canGoBack } = useNav();
  const { refreshToday } = useDraft();
  const [goals, setGoals] = useState<Goals | null>(null);
  const [loadError, setLoadError] = useState(false);
  const [loadVersion, setLoadVersion] = useState(0);
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState(false);

  useBackButton(canGoBack && !saving, pop);

  useEffect(() => {
    let alive = true;
    setLoadError(false);
    api.goals().then((targets) => {
      if (alive) setGoals(targets);
    }).catch(() => {
      if (alive) setLoadError(true);
    });
    return () => { alive = false; };
  }, [loadVersion]);

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (saving) return;
    setSaving(true);
    setSaveError(false);
    try {
      await api.patchGoals(readGoalTargets(event.currentTarget));
      refreshToday();
      window.Telegram?.WebApp.HapticFeedback?.notificationOccurred("success");
      pop();
    } catch {
      setSaveError(true);
      setSaving(false);
    }
  }

  return (
    <main className="page goal-flow">
      <header className="goal-flow-heading">
        <h1>Edit goals</h1>
      </header>
      {goals ? (
        <form onSubmit={save} aria-busy={saving}>
          <GoalFields targets={goals} disabled={saving} />
          {saveError && <p role="alert">Couldn't save your goals. Try again.</p>}
          <button className="goal-action" disabled={saving}>
            {saving ? "Saving…" : "Save goals"}
          </button>
        </form>
      ) : loadError ? (
        <>
          <p role="alert">Couldn't load your goals. Check your connection.</p>
          <button className="goal-action" type="button" onClick={() => setLoadVersion((v) => v + 1)}>
            Retry
          </button>
        </>
      ) : (
        <p role="status">Loading your goals…</p>
      )}
      <button className="goal-secondary" type="button" onClick={pop} disabled={saving}>
        Cancel
      </button>
    </main>
  );
}
