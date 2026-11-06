// @vitest-environment jsdom
// src/__tests__/webDynamicSelectionOffering.test.tsx
//
// THE WEB CLIENT MUST NOT OFFER A MODE THE SERVER REFUSES.
//
// WHAT WAS WRONG
// --------------
// The server refuses to start a dynamic symbol-selection strategy unless the
// deployment opted in (`bot_module.config.SYMBOL_SELECTION_ALLOW_DYNAMIC`,
// which DEFAULTS FALSE and is NOT set on the deployed box). The refusal is a
// property of the DEPLOYMENT.
//
// This client did not know that. Its "Dynamic (from Screener)" radio was NOT
// gated at all, and the modal's default mode was "DYNAMIC" -- so a Pro
// customer on a deployment that cannot do dynamic selection was offered a
// mode the server refuses, and the launch came back as a 503 telling them to
// choose an explicit symbol instead.
//
// The root cause of the survival was that the client was answering the wrong
// question. `canUseOracle` was a PLAN test:
//
//     const canUseOracle = isAdmin || isPro; // Oracle is available to
//                                            // admins and Pro users
//
// which answers a DIFFERENT question from the server's ("can this deployment
// do dynamic symbol selection at all?"). Two axes, one question asked of the
// wrong one.
//
// WHAT IS FIXED
// -------------
// The server publishes the answer on `GET /api/v1/capabilities`
// (`dynamicSymbolSelectionAvailable`), read from the SAME flag the guard
// reads, and this client believes it: the dynamic option is not offered
// unless the server says the deployment can do it, and the default is STATIC
// -- the mode that always works.
//
// These tests are BEHAVIOURAL. They drive the REAL component and assert what
// the customer experiences, not what the source text says.

import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { ComponentProps } from "react";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

/** What the server says RIGHT NOW. Flipped by the tests. */
const serverSays = {
	oracleAvailable: false,
	oracleDefaultConfidence: 95,
	dynamicSymbolSelectionAvailable: false,
};

vi.mock("react-i18next", () => ({
	useTranslation: () => ({
		// i18next's `t` has two shapes: `t(key, fallbackString)` and
		// `t(key, { defaultValue, ...interpolations })`. The mock must
		// handle both, or the second one renders an OBJECT as a React
		// child.
		t: (
			key: string,
			options?: string | { defaultValue?: string } | undefined,
		) => {
			if (typeof options === "string") return options;
			if (options && typeof options === "object") {
				return options.defaultValue ?? key;
			}
			return key.split(".").pop();
		},
	}),
}));

vi.mock("@/context/AuthContext", () => ({
	useAuth: () => ({
		token: "test-token",
		user: { id: 1, username: "tester", email: "t@example.com", plan: "pro" },
		isLoading: false,
	}),
}));

// The mock has to be COMPLETE: a component that calls a hook the mock does
// not define throws.
//
// The dynamic-selection capability travels in the SAME `/capabilities`
// document the oracle's answer travels in, so there is one hook and one
// answer -- and this mock is that document.
vi.mock("@/lib/api", () => ({
	useConfig: () => ({
		data: { apiKeys: [{ id: 1, isActive: true, status: "valid" }] },
	}),
	useMultiAccountBalances: () => ({ data: [] }),
	useOracleAvailability: () => ({
		data: {
			oracleAvailable: serverSays.oracleAvailable,
			oracleDefaultConfidence: serverSays.oracleDefaultConfidence,
			dynamicSymbolSelectionAvailable:
				serverSays.dynamicSymbolSelectionAvailable,
		},
		isLoading: false,
	}),
}));

import { LaunchStrategyModal } from "@/components/strategies/LaunchStrategyModal";

let onConfirm: ReturnType<typeof vi.fn>;
let alertSpy: ReturnType<typeof vi.spyOn>;

/** A strategy the customer SAVED with a dynamic symbol pool. */
const savedDynamicStrategy = {
	id: "strategy-1",
	name: "Dynamic strategy",
	symbols: [],
	symbol_selection_mode: "DYNAMIC",
	config_data: {},
} as unknown as ComponentProps<typeof LaunchStrategyModal>["strategy"];

beforeAll(() => {
	// The radix components need these to render at all.
	if (!("ResizeObserver" in globalThis)) {
		globalThis.ResizeObserver = class {
			observe() {}
			unobserve() {}
			disconnect() {}
		} as unknown as typeof ResizeObserver;
	}
	if (!Element.prototype.hasPointerCapture) {
		Element.prototype.hasPointerCapture = () => false;
	}
	if (!Element.prototype.setPointerCapture) {
		Element.prototype.setPointerCapture = () => {};
	}
	if (!Element.prototype.releasePointerCapture) {
		Element.prototype.releasePointerCapture = () => {};
	}
});

beforeEach(() => {
	serverSays.oracleAvailable = false;
	serverSays.oracleDefaultConfidence = 95;
	serverSays.dynamicSymbolSelectionAvailable = false;
	onConfirm = vi.fn();
	alertSpy = vi.spyOn(window, "alert").mockImplementation(() => {});
});

afterEach(() => {
	cleanup();
	alertSpy.mockRestore();
});

/**
 * The id of the SYMBOL-SELECTION radio option that is SELECTED.
 *
 * The radix radio item carries `data-state="checked"`, so the selection is
 * read from the DOM rather than from the component's state. The query is
 * scoped to the symbol-selection group: the modal has a second radio group
 * for the TRADING mode, and its "paper" option is checked by default.
 */
function selectedRadioId(): string | null {
	const checked = document.querySelector(
		'#symbol-static[data-state="checked"], #symbol-dynamic[data-state="checked"]',
	);
	return checked?.getAttribute("id") ?? null;
}

/** The launch button. */
function launchButton(): HTMLElement {
	return screen.getByRole("button", { name: /launch/i });
}

describe("the web launch modal on a deployment that cannot select symbols dynamically", () => {
	it("does not offer the dynamic mode at all", async () => {
		serverSays.dynamicSymbolSelectionAvailable = false;

		render(
			<LaunchStrategyModal
				isOpen={true}
				onClose={vi.fn()}
				onConfirm={onConfirm}
				strategyName="A strategy"
				currentSymbols={["BTCUSDT"]}
			/>,
		);

		await waitFor(() => {
			expect(screen.getByText("Static (Manual List)")).toBeTruthy();
		});

		// The dynamic option is NOT offered: the server would refuse it.
		expect(screen.queryByText("Dynamic (from Screener)")).toBeNull();
	});

	it("defaults to STATIC, the mode that always works", async () => {
		serverSays.dynamicSymbolSelectionAvailable = false;

		render(
			<LaunchStrategyModal
				isOpen={true}
				onClose={vi.fn()}
				onConfirm={onConfirm}
				strategyName="A strategy"
				currentSymbols={["BTCUSDT"]}
			/>,
		);

		await waitFor(() => {
			expect(screen.getByText("Static (Manual List)")).toBeTruthy();
		});

		expect(selectedRadioId()).toBe("symbol-static");
	});

	it("collapses a dynamic mode to STATIC when the deployment cannot do dynamic selection", async () => {
		serverSays.dynamicSymbolSelectionAvailable = false;

		render(
			<LaunchStrategyModal
				isOpen={true}
				onClose={vi.fn()}
				onConfirm={onConfirm}
				strategyName="A strategy"
				currentSymbols={["BTCUSDT"]}
				currentMode="DYNAMIC"
			/>,
		);

		await waitFor(() => {
			expect(screen.getByText("Static (Manual List)")).toBeTruthy();
		});

		// The mode ON SCREEN is STATIC: the mode the server would refuse is
		// not the one the customer is about to launch.
		expect(selectedRadioId()).toBe("symbol-static");
	});

	it("collapses a SAVED dynamic strategy to STATIC when the deployment cannot do dynamic selection", async () => {
		serverSays.dynamicSymbolSelectionAvailable = false;

		render(
			<LaunchStrategyModal
				isOpen={true}
				onClose={vi.fn()}
				onConfirm={onConfirm}
				strategyName="A strategy"
				currentSymbols={["BTCUSDT"]}
				strategy={savedDynamicStrategy}
			/>,
		);

		await waitFor(() => {
			expect(screen.getByText("Static (Manual List)")).toBeTruthy();
		});

		await waitFor(() => {
			// The mode ON SCREEN is STATIC: the mode the server would refuse
			// is not the one the customer is about to launch.
			expect(selectedRadioId()).toBe("symbol-static");
		});
	});

	it("refuses to launch a strategy that was saved with a dynamic mode", async () => {
		serverSays.dynamicSymbolSelectionAvailable = false;

		render(
			<LaunchStrategyModal
				isOpen={true}
				onClose={vi.fn()}
				onConfirm={onConfirm}
				strategyName="A strategy"
				// A pinned symbol, so the form's own validation (symbols are
				// required for a STATIC launch) passes and the client's
				// refusal is what stops the launch.
				currentSymbols={["BTCUSDT"]}
				currentMode="DYNAMIC"
			/>,
		);

		await waitFor(() => {
			expect(screen.getByText("Static (Manual List)")).toBeTruthy();
		});

		fireEvent.click(launchButton());

		// The form's submit handler is ASYNC (react-hook-form), so the
		// refusal lands a tick later.
		await waitFor(() => {
			expect(alertSpy).toHaveBeenCalledTimes(1);
		});

		// The launch does NOT go through, and the customer is told why.
		expect(onConfirm).not.toHaveBeenCalled();
		expect(String(alertSpy.mock.calls[0][0])).toMatch(/dynamic/i);
	});
});

describe("the web launch modal on a deployment that CAN select symbols dynamically", () => {
	it("offers the dynamic mode again, exactly as before", async () => {
		serverSays.dynamicSymbolSelectionAvailable = true;

		render(
			<LaunchStrategyModal
				isOpen={true}
				onClose={vi.fn()}
				onConfirm={onConfirm}
				strategyName="A strategy"
				currentSymbols={["BTCUSDT"]}
			/>,
		);

		await waitFor(() => {
			expect(screen.getByText("Dynamic (from Screener)")).toBeTruthy();
		});

		expect(screen.getByText("Static (Manual List)")).toBeTruthy();
	});
});
