import "./App.css";
import { useEffect, useState } from "react";
import { api, type OnboardingStatus } from "./api/client";
import { NavProvider, useNav } from "./context/nav";
import { DraftProvider } from "./context/draft";
import { useTelegram } from "./hooks/useTelegram";
import TodayScreen from "./screens/TodayScreen";
import CaptureScreen from "./screens/CaptureScreen";
import DetectScreen from "./screens/DetectScreen";
import ReviewScreen from "./screens/ReviewScreen";
import WallScreen from "./screens/WallScreen";
import TrendsScreen from "./screens/TrendsScreen";
import MealScreen from "./screens/MealScreen";
import GoalsScreen from "./screens/GoalsScreen";
import GoalsEditScreen from "./screens/GoalsEditScreen";
import OnboardingScreen from "./screens/OnboardingScreen";
import SavedMealsScreen from "./screens/SavedMealsScreen";
import SavedMealEditScreen from "./screens/SavedMealEditScreen";
import TabBar from "./components/TabBar";

function AppShell({ goalsLaunch }: { goalsLaunch: boolean }) {
  useTelegram();
  const { current, tabBarVisible } = useNav();
  const [onboarding, setOnboarding] = useState<OnboardingStatus | "loading" | null>(
    goalsLaunch ? null : "loading",
  );

  useEffect(() => {
    if (goalsLaunch) return;
    let active = true;
    api.onboarding().then((status) => {
      if (active) setOnboarding(status.pending ? status : null);
    }).catch(() => {
      if (active) setOnboarding(null);
    });
    return () => { active = false; };
  }, [goalsLaunch]);

  if (onboarding) {
    return (
      <div className="app-shell no-tab-bar">
        {onboarding === "loading" ? (
          <p className="screen-placeholder" role="status">Opening UnfatMe…</p>
        ) : (
          <OnboardingScreen
            freeLimit={onboarding.free_analysis_limit}
            onFinish={() => setOnboarding(null)}
          />
        )}
      </div>
    );
  }

  let screen;
  switch (current.screen) {
    case "today":
      screen = <TodayScreen />;
      break;
    case "capture":
      screen = <CaptureScreen />;
      break;
    case "detect":
      screen = <DetectScreen />;
      break;
    case "review":
      screen = <ReviewScreen />;
      break;
    case "wall":
      screen = <WallScreen />;
      break;
    case "trends":
      screen = <TrendsScreen />;
      break;
    case "me":
      screen = <GoalsScreen />;
      break;
    case "goals-edit":
      screen = <GoalsEditScreen />;
      break;
    case "meal":
      screen = <MealScreen />;
      break;
    case "saved":
      screen = <SavedMealsScreen />;
      break;
    case "saved-edit":
      screen = <SavedMealEditScreen />;
      break;
  }

  return (
    <div className={tabBarVisible ? "app-shell" : "app-shell no-tab-bar"}>
      {screen}
      {tabBarVisible && <TabBar />}
    </div>
  );
}

export default function App() {
  const goalsLaunch = new URLSearchParams(window.location.search).get("screen") === "goals";
  return (
    <DraftProvider>
      <NavProvider initialScreen={goalsLaunch ? "me" : "today"}>
        <AppShell goalsLaunch={goalsLaunch} />
      </NavProvider>
    </DraftProvider>
  );
}
