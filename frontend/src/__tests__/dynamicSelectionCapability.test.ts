// src/__tests__/dynamicSelectionCapability.test.ts
//
// THE DECISION IS THE SAME IN BOTH CLIENTS.
//
// The PWA and the web client must answer ONE question the same way: "can
// this DEPLOYMENT do dynamic symbol selection?". The server publishes the
// answer on `GET /api/v1/capabilities` (`dynamicSymbolSelectionAvailable`),
// read from the SAME flag the strategy-start guard reads
// (`bot_module.config.SYMBOL_SELECTION_ALLOW_DYNAMIC`), so the clients and
// the guard can never disagree.
//
// The server's answer has THREE states, and the client must keep them
// apart:
//
//   * YES     the server said the deployment can do dynamic selection;
//   * NO      the server said it cannot;
//   * UNKNOWN the server has not answered yet.
//
// While the answer is UNKNOWN the client hides the dynamic option (a client
// that shows it optimistically is not safe) and leaves the customer's OWN
// saved mode alone (rewriting it would be a silent change to their
// strategy; the server's own refusal is louder and more honest).
//
// The two decision modules are held to the SAME tests here, because the one
// thing that must never happen is the PWA refusing a mode the web client
// offers (or the other way round): the customer would be told one thing on
// one screen and another on the next.
//
// The PWA has no test runner of its own, so -- like
// `pwaOracleCapability.test.ts` -- this test lives in the repository's only
// front-end runner and imports the PWA code across the project boundary.
// That is a test-only dependency; the product code of the frontend does not
// depend on the PWA.

import { describe, expect, it } from "vitest";

import * as pwa from "../../../pwa/lib/dynamicSelectionCapability";
import * as web from "@/lib/dynamicSelectionCapability";

/**
 * Both clients, as one table.
 *
 * The two modules are separate FILES on purpose -- the PWA and the web app
 * are separate applications with separate builds -- but they must DECIDE
 * identically, so they are driven through the same cases.
 */
const CLIENTS = [
	{ name: "the PWA", module: pwa },
	{ name: "web client", module: web },
];

describe.each(CLIENTS)("$name decides from the server's answer", (client) => {
	const {
		dynamicSelectionIsKnown,
		dynamicSelectionIsUsable,
		resolveSymbolSelectionMode,
	} = client.module;

	it("says NO when the deployment cannot do dynamic selection", () => {
		expect(
			dynamicSelectionIsUsable({ dynamicSymbolSelectionAvailable: false }),
		).toBe(false);
	});

	it("says YES when the deployment can do dynamic selection", () => {
		expect(
			dynamicSelectionIsUsable({ dynamicSymbolSelectionAvailable: true }),
		).toBe(true);
	});

	it("FAILS CLOSED while the answer is still unknown", () => {
		// A client that hides the option until it has heard back is safe; a
		// client that shows it optimistically is not. So every shape of
		// "not known" answers NO...
		expect(dynamicSelectionIsUsable(undefined)).toBe(false);
		expect(dynamicSelectionIsUsable(null)).toBe(false);
		expect(dynamicSelectionIsUsable({})).toBe(false);
		expect(
			dynamicSelectionIsUsable({ dynamicSymbolSelectionAvailable: null }),
		).toBe(false);
		// ...and "not known" is NOT the same as "no".
		expect(dynamicSelectionIsKnown(undefined)).toBe(false);
		expect(dynamicSelectionIsKnown(null)).toBe(false);
		expect(dynamicSelectionIsKnown({})).toBe(true);
		expect(
			dynamicSelectionIsKnown({ dynamicSymbolSelectionAvailable: false }),
		).toBe(true);
		expect(
			dynamicSelectionIsKnown({ dynamicSymbolSelectionAvailable: true }),
		).toBe(true);
	});

	it("never sends a dynamic mode to a deployment that cannot do it", () => {
		expect(
			resolveSymbolSelectionMode("DYNAMIC", {
				dynamicSymbolSelectionAvailable: false,
			}),
		).toBe("STATIC");
	});

	it("still sends a dynamic mode to a deployment that can", () => {
		expect(
			resolveSymbolSelectionMode("DYNAMIC", {
				dynamicSymbolSelectionAvailable: true,
			}),
		).toBe("DYNAMIC");
	});

	it("leaves the customer's own saved mode alone while the answer is unknown", () => {
		// Rewriting a saved dynamic strategy to STATIC would be a silent
		// change to their strategy. The server's own refusal is louder.
		expect(resolveSymbolSelectionMode("DYNAMIC", undefined)).toBe("DYNAMIC");
		expect(resolveSymbolSelectionMode("DYNAMIC", null)).toBe("DYNAMIC");
	});

	it("leaves STATIC alone, in both directions", () => {
		expect(
			resolveSymbolSelectionMode("STATIC", {
				dynamicSymbolSelectionAvailable: false,
			}),
		).toBe("STATIC");
		expect(
			resolveSymbolSelectionMode("STATIC", {
				dynamicSymbolSelectionAvailable: true,
			}),
		).toBe("STATIC");
	});

	it("defaults to STATIC when there is no mode at all", () => {
		expect(resolveSymbolSelectionMode(undefined, undefined)).toBe("STATIC");
		expect(
			resolveSymbolSelectionMode(null, {
				dynamicSymbolSelectionAvailable: true,
			}),
		).toBe("STATIC");
	});
});

describe.each(CLIENTS)("$name refuses a saved dynamic strategy loudly", (client) => {
	const { dynamicSelectionLaunchRefusal } = client.module;

	it("refuses a strategy saved with a dynamic mode when it cannot run one", () => {
		expect(
			dynamicSelectionLaunchRefusal("DYNAMIC", {
				dynamicSymbolSelectionAvailable: false,
			}),
		).toBe("DYNAMIC_UNAVAILABLE");
	});

	it("lets a saved dynamic strategy through when the deployment can", () => {
		expect(
			dynamicSelectionLaunchRefusal("DYNAMIC", {
				dynamicSymbolSelectionAvailable: true,
			}),
		).toBeNull();
	});

	it("never refuses a saved STATIC strategy", () => {
		expect(
			dynamicSelectionLaunchRefusal("STATIC", {
				dynamicSymbolSelectionAvailable: false,
			}),
		).toBeNull();
		expect(
			dynamicSelectionLaunchRefusal("STATIC", {
				dynamicSymbolSelectionAvailable: true,
			}),
		).toBeNull();
	});

	it("never refuses a saved FIXED strategy", () => {
		// FIXED is a pinned symbol list the onboarding wizard creates. It is
		// NOT a dynamic mode, and the server's guard leaves it alone.
		expect(
			dynamicSelectionLaunchRefusal("FIXED", {
				dynamicSymbolSelectionAvailable: false,
			}),
		).toBeNull();
		expect(
			dynamicSelectionLaunchRefusal("FIXED", {
				dynamicSymbolSelectionAvailable: true,
			}),
		).toBeNull();
	});

	it("does not refuse a saved dynamic strategy while the answer is unknown", () => {
		// The client has not heard back. It must not tell the customer the
		// server cannot do something it has not asked about.
		expect(dynamicSelectionLaunchRefusal("DYNAMIC", undefined)).toBeNull();
		expect(dynamicSelectionLaunchRefusal("DYNAMIC", null)).toBeNull();
	});
});

describe("the two clients decide identically", () => {
	const cases = [
		{ capability: undefined as unknown, expected: false },
		{ capability: null, expected: false },
		{ capability: {}, expected: false },
		{
			capability: { dynamicSymbolSelectionAvailable: false },
			expected: false,
		},
		{
			capability: { dynamicSymbolSelectionAvailable: true },
			expected: true,
		},
	];

	it.each(cases)(
		"agrees about $capability",
		({ capability, expected }) => {
			expect(pwa.dynamicSelectionIsUsable(capability)).toBe(expected);
			expect(web.dynamicSelectionIsUsable(capability)).toBe(expected);
		},
	);
});
