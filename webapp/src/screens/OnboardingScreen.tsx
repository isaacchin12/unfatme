import { useEffect, useRef, useState, type FormEvent } from "react";
import { api } from "../api/client";
import GoalFields from "../components/GoalFields";
import { ACTIVITY, suggestGoals, type BodyStats } from "../lib/goalSuggestion";
import { readGoalTargets } from "../lib/goalTargets";

const STEPS = {
  welcome: [1, "Welcome to UnfatMe"],
  stats: [2, "Tell us about yourself"],
  targets: [3, "Review your daily targets"],
  log: [4, "Log your first meal"],
} as const;

export default function OnboardingScreen({ freeLimit, onFinish }: {
  freeLimit: number;
  onFinish: () => void;
}) {
  const [step, setStep] = useState<keyof typeof STEPS>("welcome");
  const [stats, setStats] = useState<FormData | null>(null);
  const [suggestion, setSuggestion] = useState<ReturnType<typeof suggestGoals>>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const heading = useRef<HTMLHeadingElement>(null);

  useEffect(() => { heading.current?.focus(); }, [step]);

  function goTo(nextStep: keyof typeof STEPS) {
    setError("");
    setStep(nextStep);
  }

  function estimate(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const values = new FormData(event.currentTarget);
    setStats(values);
    const targetWeight = values.get("targetWeight");
    const next = suggestGoals({
      sex: values.get("sex") as BodyStats["sex"],
      age: Number(values.get("age")),
      height: Number(values.get("height")),
      weight: Number(values.get("weight")),
      activity: values.get("activity") as BodyStats["activity"],
      aim: values.get("aim") as BodyStats["aim"],
      targetWeight: targetWeight ? Number(targetWeight) : undefined,
    });
    if (!next) {
      setError("We can't suggest a weight-loss target from these details. You can choose a different aim or skip to logging.");
      return;
    }
    setSuggestion(next);
    goTo("targets");
  }

  async function saveTargets(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!suggestion || busy) return;
    setBusy(true);
    setError("");
    try {
      await api.patchGoals({
        ...readGoalTargets(event.currentTarget),
        reference: suggestion.reference,
      });
      goTo("log");
    } catch {
      setError("Couldn't save your goals. Try again.");
    } finally {
      setBusy(false);
    }
  }

  async function finish() {
    if (busy) return;
    setBusy(true);
    setError("");
    try {
      await api.completeOnboarding();
      onFinish();
    } catch {
      setError("Couldn't finish setup. Try again.");
      setBusy(false);
    }
  }

  const previous = (name: string) => stats?.get(name)?.toString() ?? "";
  const [number, title] = STEPS[step];

  return (
    <main className="page goal-flow onboarding">
      <header className="goal-flow-heading">
        <p className="onboarding-step">Step {number} of {Object.keys(STEPS).length}</p>
        <h1 ref={heading} tabIndex={-1}>{title}</h1>
      </header>

      {step === "welcome" && (
        <>
          <p>Log a meal from a photo or a description and see how it fits your daily goals.</p>
          <button className="goal-action" type="button" onClick={() => goTo("stats")}>
            Set up my goals
          </button>
        </>
      )}

      {step === "stats" && (
        <>
          <p>These details help estimate daily calorie and macro targets for adults. You can edit the targets before saving.</p>
          <form onSubmit={estimate}>
            <fieldset className="onboarding-fields">
              <legend>Body stats</legend>
              <label>Sex for the estimate
                <select name="sex" defaultValue={previous("sex")} required>
                  <option value="" disabled>Select</option>
                  <option value="female">Female</option>
                  <option value="male">Male</option>
                </select>
              </label>
              <label>Age (years)
                <input name="age" type="number" inputMode="numeric" min="18" max="100" defaultValue={previous("age")} required />
              </label>
              <label>Height (cm)
                <input name="height" type="number" inputMode="numeric" min="120" max="230" defaultValue={previous("height")} required />
              </label>
              <label>Weight (kg)
                <input name="weight" type="number" inputMode="decimal" min="35" max="350" step="0.1" defaultValue={previous("weight")} required />
              </label>
            </fieldset>
            <fieldset className="onboarding-fields">
              <legend>Activity and aim</legend>
              <label>Activity
                <select name="activity" defaultValue={previous("activity")} required>
                  <option value="" disabled>Select</option>
                  {Object.entries(ACTIVITY).map(([value, { label }]) => (
                    <option key={value} value={value}>{label}</option>
                  ))}
                </select>
              </label>
              <label>Aim
                <select name="aim" defaultValue={previous("aim")} required>
                  <option value="" disabled>Select</option>
                  <option value="lose">Lose weight</option>
                  <option value="maintain">Maintain weight</option>
                  <option value="gain">Gain weight</option>
                </select>
              </label>
              <label>Target weight (kg, optional)
                <input name="targetWeight" type="number" inputMode="decimal" min="35" max="350" step="0.1" defaultValue={previous("targetWeight")} />
              </label>
            </fieldset>
            {error && <p role="alert">{error}</p>}
            <button className="goal-action">See suggested goals</button>
          </form>
        </>
      )}

      {step === "targets" && suggestion && (
        <>
          <p>Adjust these estimates before saving. You can change them anytime from Today or Goals.</p>
          <form onSubmit={saveTargets} aria-busy={busy}>
            <GoalFields targets={suggestion.targets} disabled={busy} />
            {error && <p role="alert">{error}</p>}
            <button className="goal-action" disabled={busy}>{busy ? "Saving…" : "Save goals"}</button>
          </form>
          <button type="button" className="goal-secondary" onClick={() => goTo("stats")} disabled={busy}>
            Change body stats
          </button>
        </>
      )}

      {step === "log" ? (
        <>
          <ol className="onboarding-guide">
            <li>Tap the plus button in the app, or send a meal photo or description to the bot.</li>
            <li>Review the estimate and log the meal when it looks right.</li>
            <li>Check Today to see your totals against your goals.</li>
          </ol>
          {freeLimit > 0 ? (
            <p className="onboarding-allowance">
              You get <strong>{freeLimit} free {freeLimit === 1 ? "scan" : "scans"}</strong> across Telegram and the app.
            </p>
          ) : (
            <p className="onboarding-allowance">You can log meals by hand in the app.</p>
          )}
          {error && <p role="alert">{error}</p>}
          <button className="goal-action" type="button" onClick={finish} disabled={busy}>
            {busy ? "Finishing…" : "Go to Today"}
          </button>
        </>
      ) : (
        <button className="goal-secondary" type="button" onClick={() => goTo("log")} disabled={busy}>
          Skip goal setup
        </button>
      )}
    </main>
  );
}
