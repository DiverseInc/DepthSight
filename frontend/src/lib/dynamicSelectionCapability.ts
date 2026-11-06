/**
 * The dynamic symbol-selection capability, and the decision the client makes
 * from it.
 *
 * WHY THIS EXISTS
 *
 * The server refuses to start a dynamic symbol-selection strategy unless the
 * deployment opted in (`bot_module.config.SYMBOL_SELECTION_ALLOW_DYNAMIC`,
 * which DEFAULTS FALSE). That refusal is a property of the DEPLOYMENT: it
 * says nothing about who the customer is.
 *
 * The clients were asking the wrong question. `canUseOracle` was a PLAN test
 * ("is this customer an admin or on the Pro tier?"), and the PWA's launch
 * modal shipped `const canUseOracle = true;` with a "Dynamic from Screener"
 * option that was not gated at all and "DYNAMIC" as the radio group's default
 * state. So a customer was offered a mode the server refuses, and the
 * DEFAULT launch was the refused one.
 *
 * So the client asks the server's question now: "can THIS deployment do
 * dynamic symbol selection?" The server answers it on
 * `GET /api/v1/capabilities` (`dynamicSymbolSelectionAvailable`), read from
 * the SAME flag the guard reads, so the two can never disagree.
 *
 * THREE ANSWERS, NOT TWO
 * ----------------------
 * The server's answer has three states, and the client must keep them apart:
 *
 *   * YES    the server said the deployment can do dynamic selection;
 *   * NO     the server said it cannot;
 *   * UNKNOWN the server has not answered yet (the probe has not run, or it
 *            failed).
 *
 * While the answer is UNKNOWN the client HIDES the dynamic option -- a client
 * that shows it optimistically is not safe -- and it leaves the customer's
 * OWN saved mode alone, because rewriting it to STATIC would be a silent
 * change to their strategy. The server's own refusal is a better answer than
 * a client-invented one, and it is loud.
 *
 * THIS MODULE HAS NO IMPORTS, on purpose. It is the decision, separated from
 * the fetching, so the decision can be tested without a network, a React
 * tree or a QueryClient. It mirrors `oracleCapability.ts`, and it is the
 * same module as `pwa/lib/dynamicSelectionCapability.ts` -- the two clients
 * must decide identically, so they are held to the same tests.
 */

export interface DynamicSelectionCapability {
	/**
	 * True only when this deployment can actually run a dynamic
	 * symbol-selection strategy -- that is, when the server's strategy-start
	 * guard would NOT refuse a DYNAMIC mode with a 503.
	 *
	 * False (or absent) means the clients must not OFFER a dynamic mode.
	 */
	dynamicSymbolSelectionAvailable?: boolean | null;
}

/**
 * The symbol-selection modes a client may CHOOSE between.
 *
 * A client offers a pinned list ("STATIC") or a dynamic pool ("DYNAMIC").
 */
export type ClientSymbolSelectionMode = "STATIC" | "DYNAMIC";

/**
 * The symbol-selection modes a SAVED strategy may carry.
 *
 * "FIXED" is what the onboarding wizard creates and what the server accepts
 * as a pinned symbol list. It is NOT a dynamic mode: it is not offered as a
 * choice, it is not refused, and it keeps working exactly as it did.
 */
export type SavedSymbolSelectionMode = "STATIC" | "FIXED" | "DYNAMIC";

/**
 * Has the server ANSWERED yet?
 *
 * An absent capability means "not known" -- the probe has not run, or it
 * failed. It is NOT the same as "no", and it is certainly not "yes".
 */
export function dynamicSelectionIsKnown(
	capability: DynamicSelectionCapability | null | undefined,
): boolean {
	return capability !== undefined && capability !== null;
}

/**
 * May this client OFFER a dynamic symbol-selection mode at all?
 *
 * FAILS CLOSED. An absent capability, a null capability, a failed fetch and
 * an explicit false all answer "no": a client that hides the option until it
 * has heard back is safe, and a client that shows it optimistically is not.
 */
export function dynamicSelectionIsUsable(
	capability: DynamicSelectionCapability | null | undefined,
): boolean {
	return capability?.dynamicSymbolSelectionAvailable === true;
}

/**
 * The mode the client actually sends.
 *
 * Once the server has answered NO, a dynamic mode is never sent: the server
 * would refuse it with a 503 and the customer would be shown an error for a
 * mode the client offered. "STATIC" passes through untouched.
 *
 * While the answer is still UNKNOWN the requested mode is left alone: the
 * client has not heard anything yet, and the server's own refusal is louder
 * and more honest than a client-invented one. (A NEW strategy's mode is
 * STATIC anyway -- that is the client's default.)
 */
export function resolveSymbolSelectionMode(
	requested: ClientSymbolSelectionMode | null | undefined,
	capability: DynamicSelectionCapability | null | undefined,
): ClientSymbolSelectionMode {
	if (
		requested === "DYNAMIC" &&
		dynamicSelectionIsKnown(capability) &&
		!dynamicSelectionIsUsable(capability)
	) {
		return "STATIC";
	}
	return requested ?? "STATIC";
}

/**
 * The reason a launch must be REFUSED, or null when it may proceed.
 *
 * A strategy SAVED with a dynamic mode cannot be launched as static
 * without silently becoming a different strategy: the symbol list it was
 * saved with was never pinned, so there is nothing to fall back to. The
 * customer is told, rather than the server answering with a 503.
 *
 * A saved "STATIC" or "FIXED" strategy is never refused here, and a saved
 * dynamic strategy is never refused while the server has not answered yet.
 *
 * This mirrors `oracleLaunchRefusal` in `oracleCapability.ts`.
 */
export type DynamicSelectionRefusal = "DYNAMIC_UNAVAILABLE" | null;

export function dynamicSelectionLaunchRefusal(
	savedMode: SavedSymbolSelectionMode | null | undefined,
	capability: DynamicSelectionCapability | null | undefined,
): DynamicSelectionRefusal {
	if (
		savedMode === "DYNAMIC" &&
		dynamicSelectionIsKnown(capability) &&
		!dynamicSelectionIsUsable(capability)
	) {
		return "DYNAMIC_UNAVAILABLE";
	}
	return null;
}
