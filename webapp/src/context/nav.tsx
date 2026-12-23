import {
  createContext,
  useCallback,
  useContext,
  useMemo,
  useReducer,
  type ReactNode,
} from "react";

export type Screen =
  | "today"
  | "capture"
  | "detect"
  | "review"
  | "wall"
  | "trends"
  | "me"
  | "goals-edit"
  | "meal"
  | "saved"
  | "saved-edit";

export interface NavFrame {
  screen: Screen;
  params?: Record<string, unknown>;
}

// Root tabs render the shell tab bar; capture/meal are pushed sub-flows that hide it.
const ROOT_TABS: ReadonlySet<Screen> = new Set<Screen>([
  "today",
  "wall",
  "trends",
  "me",
]);

interface NavState {
  stack: NavFrame[];
}

type NavAction =
  | { type: "push"; frame: NavFrame }
  | { type: "pop" }
  | { type: "replace"; frame: NavFrame }
  | { type: "resetRoot" };

function reducer(state: NavState, action: NavAction): NavState {
  switch (action.type) {
    case "push":
      return { stack: [...state.stack, action.frame] };
    case "pop":
      // Never empty the stack; the root frame always stays.
      return state.stack.length > 1
        ? { stack: state.stack.slice(0, -1) }
        : state;
    case "replace":
      return { stack: [...state.stack.slice(0, -1), action.frame] };
    case "resetRoot":
      // Collapse the whole sub-flow back to the today root. Used after a meal is
      // logged so the back button does not return to review/detect/capture.
      return { stack: [{ screen: "today" }] };
    default:
      return state;
  }
}

interface NavValue {
  current: NavFrame;
  stack: NavFrame[];
  push: (frame: NavFrame) => void;
  pop: () => void;
  replace: (frame: NavFrame) => void;
  resetRoot: () => void;
  canGoBack: boolean;
  tabBarVisible: boolean;
}

const NavContext = createContext<NavValue | undefined>(undefined);

export function NavProvider({
  children,
  initialScreen = "today",
}: { children: ReactNode; initialScreen?: "today" | "me" }) {
  const [state, dispatch] = useReducer(reducer, { stack: [{ screen: initialScreen }] });

  const push = useCallback((frame: NavFrame) => dispatch({ type: "push", frame }), []);
  const pop = useCallback(() => dispatch({ type: "pop" }), []);
  const replace = useCallback(
    (frame: NavFrame) => dispatch({ type: "replace", frame }),
    [],
  );
  const resetRoot = useCallback(() => dispatch({ type: "resetRoot" }), []);

  const value = useMemo<NavValue>(() => {
    const current = state.stack[state.stack.length - 1];
    const canGoBack = state.stack.length > 1;
    const tabBarVisible = state.stack.length === 1 && ROOT_TABS.has(current.screen);
    return { current, stack: state.stack, push, pop, replace, resetRoot, canGoBack, tabBarVisible };
  }, [state.stack, push, pop, replace, resetRoot]);

  return <NavContext.Provider value={value}>{children}</NavContext.Provider>;
}

export function useNav(): NavValue {
  const ctx = useContext(NavContext);
  if (!ctx) throw new Error("useNav must be used within a NavProvider");
  return ctx;
}
