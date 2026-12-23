import { useNav, type Screen } from "../context/nav";
import { useDraft } from "../context/draft";

// Bottom tab bar with a central camera FAB. The four root tabs swap the stack
// top via replace (they are siblings, not pushed history); the FAB pushes the
// Capture frame so the Telegram BackButton can pop it. Icons are inline SVG (no
// icon font).
export default function TabBar() {
  const { current, replace, push } = useNav();
  const { resetDraft } = useDraft();

  const tab = (screen: Screen, label: string, icon: React.ReactNode) => {
    const on = current.screen === screen;
    return (
      <button
        className={on ? "navbtn on" : "navbtn"}
        aria-current={on ? "page" : undefined}
        onClick={() => replace({ screen })}
      >
        <svg className="navic" viewBox="0 0 24 24" fill="none">
          {icon}
        </svg>
        {label}
      </button>
    );
  };

  return (
    <div className="nav">
      {tab(
        "today",
        "Today",
        <path d="M4 13h7V4H4v9zM13 20h7V4h-7v16zM4 20h7v-5H4v5z" fill="currentColor" />,
      )}
      {tab(
        "wall",
        "Wall",
        <>
          <rect x="3" y="3" width="7" height="7" rx="1.5" fill="currentColor" />
          <rect x="14" y="3" width="7" height="7" rx="1.5" fill="currentColor" />
          <rect x="3" y="14" width="7" height="7" rx="1.5" fill="currentColor" />
          <rect x="14" y="14" width="7" height="7" rx="1.5" fill="currentColor" />
        </>,
      )}
      <div className="fabwrap">
        <button className="fab" aria-label="Log a meal" onClick={() => { resetDraft(); push({ screen: "capture" }); }}>
          <svg width="27" height="27" viewBox="0 0 24 24" fill="none">
            <path
              d="M12 6v12M6 12h12"
              stroke="#fff"
              strokeWidth="2.6"
              strokeLinecap="round"
            />
          </svg>
        </button>
      </div>
      {tab(
        "trends",
        "Trends",
        <path
          d="M4 19V10M9 19V5M14 19v-6M19 19v-9"
          stroke="currentColor"
          strokeWidth="2.4"
          strokeLinecap="round"
        />,
      )}
      {tab(
        "me",
        "Goals",
        <>
          <circle cx="12" cy="8" r="4" stroke="currentColor" strokeWidth="2" />
          <path
            d="M5 20c0-3.5 3-6 7-6s7 2.5 7 6"
            stroke="currentColor"
            strokeWidth="2"
            strokeLinecap="round"
          />
        </>,
      )}
    </div>
  );
}
