// @vitest-environment jsdom
// src/__tests__/pwaDynamicSelectionOffering.test.tsx
//
// THE PWA MUST NOT OFFER A MODE THE SERVER REFUSES.
//
// WHAT WAS WRONG
// --------------
// The server refuses to start a dynamic symbol-selection strategy unless the
// deployment opted in (`bot_module.config.SYMBOL_SELECTION_ALLOW_DYNAMIC`,
// which DEFAULTS FALSE and is NOT set on the deployed box). The refusal is a
// property of the DEPLOYMENT.
//
// The PWA's launch modal did not know that. Its "Dynamic (from screener)"
// option was NOT gated at all, and the radio group's DEFAULT state was
// "DYNAMIC" -- so the DEFAULT launch was the one the server refuses with a
// 503:
//
//     const [symbolSelectionMode, setSymbolSelectionMode] = useState<
//         "STATIC" | "DYNAMIC"
//     >("DYNAMIC");
//
// The root cause of the survival was that the clients were answering the
// wrong question. `canUseOracle` was a PLAN test ("is this customer an
// admin or on the Pro tier?"), which answers a DIFFERENT question from the
// server's ("can this deployment do dynamic symbol selection at all?").
//
// WHAT IS FIXED
// -------------
// The server publishes the answer on `GET /api/v1/capabilities`
// (`dynamicSymbolSelectionAvailable`), read from the SAME flag the guard
// reads, and this client believes it: the dynamic option is not offered
// unless the server says the deployment can do it, and the default is
// STATIC -- the mode that always works.
//
// These tests are BEHAVIOURAL. They drive the REAL PWA component and assert
// what the customer experiences. They are not greps of the component's
// source text.
//
// The capability hook is mocked here, so the answer is SYNCHRONOUS and the
// test is deterministic. The hook's own behaviour -- that it really fetches
// the server's document and really carries the answer -- is proved in
// `pwaDynamicSelectionCapability.test.tsx`.
//
// The PWA has no test runner of its own, so -- like `pwaOracleCapability.test.ts`
// and `pwaOracleLaunch.test.tsx` -- this test lives in the repository's only
// front-end runner and imports the PWA code across the project boundary.
// That is a test-only dependency; the product code of the frontend does not
// depend on the PWA.

import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { FC } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

/** What the server says RIGHT NOW. Flipped by the tests. */
const serverSays = {
	oracleAvailable: false,
	oracleDefaultConfidence: 95,
	dynamicSymbolSelectionAvailable: false,
};

vi.mock("react-i18next", () => ({
	useTranslation: () => ({
		t: (key: string, fallback?: string) => fallback ?? key.split(".").pop(),
	}),
}));

vi.mock("../../../pwa/contexts/AuthContext", () => ({
	useAuth: () => ({
		user: {
			id: 1,
			username: "tester",
			email: "tester@example.com",
			plan: "pro",
			role: "user",
		},
		isLoading: false,
	}),
}));

// The ONE capability hook. It carries the whole server document, so the
// dynamic-selection answer travels in it.
vi.mock("../../../pwa/lib/useOracleAvailability", () => ({
	useOracleAvailability: () => ({
		oracleAvailable: serverSays.oracleAvailable,
		loaded: true,
		defaultConfidence: serverSays.oracleDefaultConfidence,
		capability: {
			oracleAvailable: serverSays.oracleAvailable,
			oracleDefaultConfidence: serverSays.oracleDefaultConfidence,
			dynamicSymbolSelectionAvailable:
				serverSays.dynamicSymbolSelectionAvailable,
		},
	}),
}));

import PwaLaunchStrategyModal from "../../../pwa/components/LaunchStrategyModal";
import type { DisplayStrategy } from "../../../pwa/types";

/**
 * The PWA is a SEPARATE application with its OWN React (19) and its own
 * `@types/react`; this project is on React 18. At RUNTIME there is one React
 * (`frontend/vitest.config.ts` sets `dedupe: ["react", "react-dom",
 * "react-i18next"]`). At TYPE level the two do not meet, so the component is
 * re-typed AT THE BOUNDARY. The cast is a TYPE-level re-typing only: it does
 * not change the function object the test renders.
 */
interface PwaLaunchModalProps {
	isOpen: boolean;
	onClose: () => void;
	onSubmit: (details: unknown) => void;
	strategy: unknown;
}
const LaunchStrategyModal =
	PwaLaunchStrategyModal as unknown as FC<PwaLaunchModalProps>;

/** A strategy the customer SAVED with a dynamic symbol pool. */
// biome-ignore lint/suspicious/noExplicitAny: the PWA's own test seam
const savedDynamicStrategy = {
	id: "strategy-1",
	name: "Dynamic strategy",
	symbols: [],
	symbol_selection_mode: "DYNAMIC",
	config_data: {},
} as unknown as DisplayStrategy;

/** A strategy the customer SAVED with a pinned symbol list. */
// biome-ignore lint/suspicious/noExplicitAny: the PWA's own test seam
const savedStaticStrategy = {
	id: "strategy-2",
	name: "Static strategy",
	symbols: ["BTCUSDT"],
	symbol_selection_mode: "STATIC",
	config_data: {},
} as unknown as DisplayStrategy;

let onSubmit: ReturnType<typeof vi.fn>;
let alertSpy: ReturnType<typeof vi.spyOn>;

/** The launch button. The modal's TITLE carries the same label, so the role
 * is what makes the query unambiguous. */
function launchButton(): HTMLElement {
	return screen.getByRole("button", { name: "launchStrategy" });
}

/**
 * Is this radio option the SELECTED one?
 *
 * The PWA's RadioOption marks the selected option with a filled dot, so the
 * selection is read from the DOM rather than from the component's state.
 */
function radioOptionIsSelected(title: string): boolean {
	const titleNode = screen.getByText(title);
	const option = titleNode.closest("div.p-3");
	return option !== null && option.querySelector(".w-2") !== null;
}

beforeEach(() => {
	serverSays.oracleAvailable = false;
	serverSays.oracleDefaultConfidence = 95;
	serverSays.dynamicSymbolSelectionAvailable = false;
	onSubmit = vi.fn();
	alertSpy = vi.spyOn(window, "alert").mockImplementation(() => {});
});

afterEach(() => {
	cleanup();
	alertSpy.mockRestore();
});

describe("the PWA launch modal on a deployment that cannot select symbols dynamically", () => {
	it("does not offer the dynamic mode at all", async () => {
		serverSays.dynamicSymbolSelectionAvailable = false;

		render(
			<LaunchStrategyModal
				isOpen={true}
				onClose={vi.fn()}
				onSubmit={onSubmit}
				strategy={savedStaticStrategy}
			/>,
		);

		await waitFor(() => {
			expect(screen.getByText("staticManualList")).toBeTruthy();
		});

		// The dynamic option is NOT offered: the server would refuse it.
		expect(screen.queryByText("dynamicFromScreener")).toBeNull();
	});

	it("defaults to STATIC, the mode that always works", async () => {
		serverSays.dynamicSymbolSelectionAvailable = false;

		render(
			<LaunchStrategyModal
				isOpen={true}
				onClose={vi.fn()}
				onSubmit={onSubmit}
				strategy={null}
			/>,
		);

		await waitFor(() => {
			expect(screen.getByText("staticManualList")).toBeTruthy();
		});

		expect(radioOptionIsSelected("staticManualList")).toBe(true);
	});

	it("collapses a saved dynamic strategy to STATIC when the deployment cannot do dynamic selection", async () => {
		serverSays.dynamicSymbolSelectionAvailable = false;

		render(
			<LaunchStrategyModal
				isOpen={true}
				onClose={vi.fn()}
				onSubmit={onSubmit}
				strategy={savedDynamicStrategy}
			/>,
		);

		await waitFor(() => {
			expect(screen.getByText("staticManualList")).toBeTruthy();
		});

		await waitFor(() => {
			// The mode ON SCREEN is STATIC: the mode the server would refuse
			// is not the one the customer is about to launch.
			expect(radioOptionIsSelected("staticManualList")).toBe(true);
		});
	});

	it("refuses to launch a strategy that was saved with a dynamic mode", async () => {
		serverSays.dynamicSymbolSelectionAvailable = false;

		render(
			<LaunchStrategyModal
				isOpen={true}
				onClose={vi.fn()}
				onSubmit={onSubmit}
				strategy={savedDynamicStrategy}
			/>,
		);

		await waitFor(() => {
			expect(screen.getByText("staticManualList")).toBeTruthy();
		});

		fireEvent.click(launchButton());

		// The launch does NOT go through, and the customer is told why.
		expect(onSubmit).not.toHaveBeenCalled();
		expect(alertSpy).toHaveBeenCalledTimes(1);
		expect(String(alertSpy.mock.calls[0][0])).toMatch(/dynamic/i);
	});

	it("still launches a pinned strategy exactly as before", async () => {
		serverSays.dynamicSymbolSelectionAvailable = false;

		render(
			<LaunchStrategyModal
				isOpen={true}
				onClose={vi.fn()}
				onSubmit={onSubmit}
				strategy={savedStaticStrategy}
			/>,
		);

		await waitFor(() => {
			expect(screen.getByText("staticManualList")).toBeTruthy();
		});

		fireEvent.click(launchButton());

		expect(onSubmit).toHaveBeenCalledTimes(1);
		const payload = onSubmit.mock.calls[0][0];
		expect(payload.symbolSelectionMode).toBe("STATIC");
		expect(payload.symbols).toBe("BTCUSDT");
	});
});

describe("the PWA launch modal on a deployment that CAN select symbols dynamically", () => {
	it("offers the dynamic mode again, exactly as before", async () => {
		serverSays.dynamicSymbolSelectionAvailable = true;

		render(
			<LaunchStrategyModal
				isOpen={true}
				onClose={vi.fn()}
				onSubmit={onSubmit}
				strategy={savedStaticStrategy}
			/>,
		);

		await waitFor(() => {
			expect(screen.getByText("dynamicFromScreener")).toBeTruthy();
		});

		expect(screen.getByText("staticManualList")).toBeTruthy();
	});

	it("launches a strategy that was saved with a dynamic mode", async () => {
		serverSays.dynamicSymbolSelectionAvailable = true;

		render(
			<LaunchStrategyModal
				isOpen={true}
				onClose={vi.fn()}
				onSubmit={onSubmit}
				strategy={savedDynamicStrategy}
			/>,
		);

		await waitFor(() => {
			expect(screen.getByText("dynamicFromScreener")).toBeTruthy();
		});

		fireEvent.click(launchButton());

		expect(onSubmit).toHaveBeenCalledTimes(1);
		const payload = onSubmit.mock.calls[0][0];
		expect(payload.symbolSelectionMode).toBe("DYNAMIC");
	});
});
