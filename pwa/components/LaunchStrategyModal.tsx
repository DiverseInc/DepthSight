// pwa/components/LaunchStrategyModal.tsx

import type React from "react";
import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import { useAuth } from "../contexts/AuthContext";
import {
	dynamicSelectionIsUsable,
	dynamicSelectionLaunchRefusal,
	resolveSymbolSelectionMode,
} from "../lib/dynamicSelectionCapability";
import {
	effectiveOracleConfidence,
	oracleLaunchRefusal,
	savedDynamicMode,
} from "../lib/oracleCapability";
import { useOracleAvailability } from "../lib/useOracleAvailability";
import type { DisplayStrategy } from "../types";

interface LaunchStrategyModalProps {
	isOpen: boolean;
	onClose: () => void;
	onSubmit: (details: LaunchFormData) => void;
	strategy: DisplayStrategy | null;
}

export interface LaunchFormData {
	mode: "live" | "paper";
	symbolSelectionMode: "STATIC" | "DYNAMIC";
	symbols?: string;

	// Dynamic settings
	dynamicMode: "DYNAMIC_NATR" | "DYNAMIC_ORACLE";
	minNatr?: number;
	oracleRegime?: string; // "0", "1", "2"
	oracleConfidence?: number;
	maxConcurrentSymbols?: number;

	// ML & Regime settings
	useMlConfirmation?: boolean;
	breakevenOnRegimeChange?: boolean;
}

const LaunchStrategyModal: React.FC<LaunchStrategyModalProps> = ({
	isOpen,
	onClose,
	onSubmit,
	strategy,
}) => {
	const { t } = useTranslation("pwa-common");
	const { user } = useAuth();
	const isAdmin = user?.role === "admin";
	const isPro = user?.plan === "pro";

	// The oracle is NOT available to everyone. It was a constant here:
	//
	//     const canUseOracle = true; // Oracle is available to everyone
	//
	// on a server whose api container logged, once per worker:
	//     WARNING [api.simulation_router:122] - Oracle model not found at
	//     /app/data/oracle_model.joblib
	//
	// The server is the only thing that knows, so the server is asked.
	// The answer is NO until a real model is deployed, and the whole
	// oracle UI below switches itself on the day one is.
	const {
		oracleAvailable: canUseOracle,
		defaultConfidence,
		capability,
	} = useOracleAvailability();

	// DYNAMIC SYMBOL SELECTION IS NOT A PLAN QUESTION, IT IS A DEPLOYMENT
	// QUESTION.
	//
	// The server refuses to start a dynamic symbol-selection strategy
	// unless this deployment opted in
	// (`bot_module.config.SYMBOL_SELECTION_ALLOW_DYNAMIC`, DEFAULT FALSE).
	// Until now this modal did not know that: the "Dynamic from Screener"
	// option below was NOT gated at all, and the radio group's DEFAULT was
	// "DYNAMIC" -- so the default launch was the one the server refuses
	// with a 503.
	//
	// The server is the only thing that knows, so the server is asked, and
	// the answer is NO until an operator opts in. The whole dynamic mode
	// switches itself on the day they do.
	const dynamicSelectionAvailable =
		dynamicSelectionIsUsable(capability);

	const [mode, setMode] = useState<"paper" | "live">("paper");
	// STATIC is the default, because STATIC always works and DYNAMIC may
	// not. It used to be "DYNAMIC", which made the refused launch the
	// default one.
	const [symbolSelectionMode, setSymbolSelectionMode] = useState<
		"STATIC" | "DYNAMIC"
	>("STATIC");
	const [symbols, setSymbols] = useState("");

	// Dynamic settings
	const [dynamicMode, setDynamicMode] = useState<
		"DYNAMIC_NATR" | "DYNAMIC_ORACLE"
	>("DYNAMIC_NATR");
	const [minNatr, setMinNatr] = useState(1.5);
	// NO default regime and NO default confidence. Both are measurements
	// only a loaded model could produce, and there is none: the old
	// `useState("1")` / `useState(95)` put a regime and a 95% confidence on
	// screen that no model had ever produced. They start unset and are
	// filled from the strategy's OWN stored settings, when it has any.
	const [oracleRegime, setOracleRegime] = useState<string | undefined>(
		undefined,
	);
	const [oracleConfidence, setOracleConfidence] = useState<number | undefined>(
		undefined,
	);
	// The confidence the customer SEES, and the one that is SENT. It is
	// the customer's own choice when they made one, and otherwise the
	// server's DECLARED threshold (sent as `oracleDefaultConfidence` on
	// /api/v1/capabilities). It is never a number this client invented:
	// the old `useState(95)` put a 95% confidence on screen that no model
	// had ever produced.
	const shownConfidence = effectiveOracleConfidence(
		oracleConfidence,
		defaultConfidence,
	);
	const [maxConcurrentSymbols, setMaxConcurrentSymbols] = useState(5);

	// ML & Regime settings
	const [useMlConfirmation, setUseMlConfirmation] = useState(false);
	const [breakevenOnRegimeChange, setBreakevenOnRegimeChange] = useState(false);

	useEffect(() => {
		const timer = setTimeout(() => {
			if (strategy) {
				const currentSymbols = strategy.symbols?.join(", ") || "";
				setSymbols(currentSymbols);

				if (strategy.symbol_selection_mode) {
					// A deployment that cannot do dynamic selection never
					// shows a dynamic mode: the server would refuse the
					// launch with a 503. The strategy's OWN saved mode is
					// still READ -- the refusal in handleSubmit is loud,
					// not silent -- but the radio group cannot offer it.
					setSymbolSelectionMode(
						resolveSymbolSelectionMode(
							strategy.symbol_selection_mode as "STATIC" | "DYNAMIC",
							capability,
						),
					);
				}

				// Load dynamic settings from strategy config
				// eslint-disable-next-line @typescript-eslint/no-explicit-any
				const configData = strategy.config_data as Record<string, any>;
				if (configData) {
					// Determine dynamic mode
					if (configData.natr_settings) {
						setDynamicMode("DYNAMIC_NATR");
						setMinNatr(configData.natr_settings.min_natr || 1.5);
					} else if (canUseOracle) {
						setDynamicMode("DYNAMIC_ORACLE");
					}

					if (configData.oracle_settings) {
						// The strategy's OWN stored values, exactly as they are.
						// The old `|| "1"` and `|| 95` invented a regime and a
						// 95% confidence for a strategy that had never been
						// given one.
						setOracleRegime(configData.oracle_settings.regime?.toString());
						setOracleConfidence(configData.oracle_settings.confidence);
					}

					setMaxConcurrentSymbols(configData.max_concurrent_symbols || 5);
					setUseMlConfirmation(configData.use_ml_confirmation ?? false);
					setBreakevenOnRegimeChange(
						configData.breakeven_on_regime_change ?? false,
					);
				}
			}
		}, 0);
		return () => clearTimeout(timer);
	}, [strategy, canUseOracle, capability]);

	if (!isOpen) return null;

	const handleSubmit = () => {
		// A strategy SAVED with a dynamic symbol-selection mode cannot be
		// launched on a deployment that cannot do dynamic selection.
		//
		// It used to be launched anyway, and the server refused it with a
		// 503 that told the customer to "choose an explicit symbol
		// instead" -- a mode they had already been offered, and chosen. The
		// client says it plainly instead, before anything else, because
		// this is the reason the mode is not there.
		const savedSelectionMode = strategy?.symbol_selection_mode ?? "STATIC";
		if (
			dynamicSelectionLaunchRefusal(
				savedSelectionMode,
				capability,
			) === "DYNAMIC_UNAVAILABLE"
		) {
			alert(
				t(
					"launchStrategyModal.dynamicUnavailableForSavedStrategy",
					"This strategy was saved with dynamic symbol selection, and this server cannot do dynamic symbol selection. It cannot be launched as it is — choose a different symbol selection instead.",
				),
			);
			return;
		}

		// The mode that is actually SENT. A dynamic mode is never sent to a
		// deployment that cannot do it.
		const resolvedMode = resolveSymbolSelectionMode(
			symbolSelectionMode,
			capability,
		);

		if (resolvedMode === "STATIC" && !symbols.trim()) {
			alert(t("launchStrategyModal.fillSymbolsForStatic"));
			return;
		}

		// A strategy the customer SAVED as an oracle strategy must not be
		// relaunched under a different symbol-selection mode.
		//
		// It used to be:
		//
		//     dynamicMode: canUseOracle ? dynamicMode : "DYNAMIC_NATR",
		//
		// so with no oracle model the customer's DYNAMIC_ORACLE strategy
		// was quietly relaunched as a NATR one -- a different strategy from
		// the one they chose, launched without a word. There is no oracle
		// filter to run, so the launch FAILS LOUDLY instead.
		const savedMode = savedDynamicMode(strategy?.config_data);
		if (oracleLaunchRefusal(savedMode, canUseOracle) === "ORACLE_UNAVAILABLE") {
			alert(
				t(
					"launchStrategyModal.oracleUnavailableForSavedStrategy",
					"This strategy was saved with the Oracle filter, and this server has no oracle model. It cannot be launched as it is.",
				),
			);
			return;
		}

		// A regime filter needs a regime. The server's own contract
		// refuses a DYNAMIC_ORACLE strategy without one
		// (bot_module/symbol_selection.py: "oracle_regime must be provided
		// for DYNAMIC_ORACLE mode"), so the client says it here rather
		// than letting the launch fail later with no explanation.
		if (
			resolvedMode === "DYNAMIC" &&
			dynamicMode === "DYNAMIC_ORACLE" &&
			canUseOracle &&
			(oracleRegime === undefined || oracleRegime === "")
		) {
			alert(t("launchStrategyModal.oracleRegimeRequired"));
			return;
		}

		onSubmit({
			mode,
			// The mode that is actually SENT. It is NOT silently replaced
			// with another one: the case where the deployment cannot do
			// dynamic selection is refused above, loudly.
			symbolSelectionMode: resolvedMode,
			symbols: resolvedMode === "STATIC" ? symbols : undefined,
			// The mode the customer chose. It is NOT silently replaced with
			// another one: the case where the oracle is gone is refused
			// above, loudly.
			dynamicMode,
			minNatr,
			// The regime and the confidence the customer chose, or the
			// server's declared confidence threshold. With no oracle there
			// are no oracle numbers to send: an ABSENT value is honest, a
			// made-up 95 is not.
			oracleRegime: canUseOracle ? oracleRegime : undefined,
			oracleConfidence: canUseOracle ? (shownConfidence ?? undefined) : undefined,
			maxConcurrentSymbols,
			useMlConfirmation,
			breakevenOnRegimeChange,
		});
	};

	return (
		<>
			<div
				className={`fixed inset-0 bg-black/50 z-40 transition-opacity duration-300 ${
					isOpen
						? "opacity-100 pointer-events-auto"
						: "opacity-0 pointer-events-none"
				}`}
				onClick={onClose}
			></div>
			<div
				className={`fixed top-1/2 left-1/2 -translate-x-1/2 -translate-y-1/2 w-[90%] max-w-md max-h-[85vh] overflow-y-auto bg-[hsl(var(--card))] rounded-3xl shadow-[-4px_0_20px_rgba(0,0,0,0.1)] p-6 z-50 transition-all duration-300 ease-out ${
					isOpen ? "scale-100 opacity-100" : "scale-95 opacity-0"
				}`}
			>
				<h2 className="text-xl font-medium mb-1 text-[hsl(var(--card-foreground))]">
					{t("launchStrategyModal.launchStrategy")}
				</h2>
				<p className="text-sm text-[hsl(var(--muted-foreground))] mb-5">
					{strategy?.name}
				</p>

				{/* Trading Mode */}
				<div className="mb-5">
					<label className="text-sm text-[hsl(var(--muted-foreground))] mb-2 block font-medium">
						{t("launchStrategyModal.tradingMode")}
					</label>
					<div className="space-y-2">
						<RadioOption
							selected={mode === "paper"}
							onClick={() => setMode("paper")}
							title={t("launchStrategyModal.paperTrading")}
							description={t("launchStrategyModal.paperTradingDescription")}
						/>
						<RadioOption
							selected={mode === "live"}
							onClick={() => setMode("live")}
							title={t("launchStrategyModal.liveTrading")}
							description={t("launchStrategyModal.liveTradingDescription")}
							highlight={true}
						/>
					</div>
				</div>

				{/* Symbol Selection Mode */}
				<div className="mb-5">
					<label className="text-sm text-[hsl(var(--muted-foreground))] mb-2 block font-medium">
						{t("launchStrategyModal.symbolSelection")}
					</label>
					<div className="space-y-2">
					{/* THE SERVER REFUSES A DYNAMIC MODE UNLESS THIS DEPLOYMENT
					    OPTED IN, so the client does not OFFER one. This option
					    used to be rendered UNGATED -- and "DYNAMIC" was the
					    radio group's default -- so the default launch was the
					    one the server refuses with a 503. */}
					{dynamicSelectionAvailable && (
						<RadioOption
							selected={symbolSelectionMode === "DYNAMIC"}
							onClick={() => setSymbolSelectionMode("DYNAMIC")}
							title={t("launchStrategyModal.dynamicFromScreener")}
							description={t(
								"launchStrategyModal.dynamicFromScreenerDescription",
							)}
						/>
					)}
						<RadioOption
							selected={symbolSelectionMode === "STATIC"}
							onClick={() => setSymbolSelectionMode("STATIC")}
							title={t("launchStrategyModal.staticManualList")}
							description={t("launchStrategyModal.staticManualListDescription")}
						/>
					</div>
				</div>

				{/* DYNAMIC MODE SETTINGS */}
				{symbolSelectionMode === "DYNAMIC" && (
					<div className="mb-5 p-4 bg-[hsl(var(--secondary)/0.3)] rounded-lg space-y-4">
						<label className="text-sm font-medium text-[hsl(var(--card-foreground))] block">
							{t(
								"launchStrategyModal.dynamicSettings",
								"Dynamic Selection Settings",
							)}
						</label>

						{/* Dynamic Sub-Mode Selection */}
						<select
							className="w-full p-3 bg-[hsl(var(--secondary))] border border-[hsl(var(--border))] rounded-lg text-base text-[hsl(var(--foreground))] outline-none transition-all focus:border-[hsl(var(--primary))]"
							value={dynamicMode}
							onChange={(e) =>
								setDynamicMode(
									e.target.value as "DYNAMIC_NATR" | "DYNAMIC_ORACLE",
								)
							}
						>
							{canUseOracle && (
								<option value="DYNAMIC_ORACLE">
									{t("launchStrategyModal.oracleFilter", "Oracle Filter")}
								</option>
							)}
							<option value="DYNAMIC_NATR">
								{t(
									"launchStrategyModal.lowVolatilityNatr",
									"Low Volatility (NATR)",
								)}
							</option>
						</select>

						{/* THE ORACLE IS NOT AVAILABLE: say so, plainly.
						    The Oracle option above is not offered, because
						    there is no model to filter on. Hiding it alone
						    reads as "the screen is broken" rather than "this
						    server has no oracle model", so it is stated. */}
						{!canUseOracle && (
							<p className="text-xs text-[hsl(var(--muted-foreground))]">
								{t(
									"launchStrategyModal.oracleUnavailable",
									"Oracle filter unavailable: this server has no oracle model deployed.",
								)}
							</p>
						)}

						{/* ORACLE SPECIFIC */}
						{dynamicMode === "DYNAMIC_ORACLE" && canUseOracle && (
							<>
								<div>
									<label className="text-xs text-[hsl(var(--muted-foreground))] mb-1 block">
										{t("launchStrategyModal.requiredRegime", "Required Regime")}
									</label>
									<select
										className="w-full p-3 bg-[hsl(var(--secondary))] border border-[hsl(var(--border))] rounded-lg text-base text-[hsl(var(--foreground))] outline-none"
										value={oracleRegime ?? ""}
										onChange={(e) => setOracleRegime(e.target.value)}
									>
										{/* No regime is preselected: a preselected
										    regime would claim a measurement that was
										    never made. The customer picks one. */}
										<option value="">
											{t(
												"launchStrategyModal.oracleRegimeUnset",
												"-- select a regime --",
											)}
										</option>
										<option value="0">
											{t("launchStrategyModal.oracleRegimeParanoiaFull")}
										</option>
										<option value="1">
											{t("launchStrategyModal.oracleRegimeAmnesiaFull")}
										</option>
										<option value="2">
											{t("launchStrategyModal.oracleRegimeSchizophreniaFull")}
										</option>
									</select>
								</div>
								<div>
									<div className="flex justify-between mb-1">
										<label className="text-xs text-[hsl(var(--muted-foreground))]">
											{t(
												"launchStrategyModal.minConfidence",
												"Min Confidence (%)",
											)}
										</label>
										<span className="text-xs text-[hsl(var(--muted-foreground))]">
											{shownConfidence ?? 0}%
										</span>
									</div>
									<input
										type="range"
										min="0"
										max="100"
										value={shownConfidence ?? 0}
										onChange={(e) =>
											setOracleConfidence(parseInt(e.target.value, 10))
										}
										className="w-full accent-[hsl(var(--primary))]"
									/>
								</div>
							</>
						)}

						{/* NATR SPECIFIC */}
						{dynamicMode === "DYNAMIC_NATR" && (
							<div>
								<label className="text-xs text-[hsl(var(--muted-foreground))] mb-1 block">
									{t("launchStrategyModal.minNatr", "Min NATR")}
								</label>
								<input
									type="number"
									step="0.1"
									className="w-full p-3 bg-[hsl(var(--secondary))] border border-[hsl(var(--border))] rounded-lg text-base text-[hsl(var(--foreground))] outline-none"
									value={minNatr}
									onChange={(e) => setMinNatr(parseFloat(e.target.value))}
								/>
							</div>
						)}

						{/* Max Concurrent */}
						<div className="border-t border-[hsl(var(--border))] pt-3">
							<label className="text-xs text-[hsl(var(--muted-foreground))] mb-1 block">
								{t(
									"launchStrategyModal.maxConcurrentSymbols",
									"Max Concurrent Symbols",
								)}
							</label>
							<input
								type="number"
								className="w-full p-3 bg-[hsl(var(--secondary))] border border-[hsl(var(--border))] rounded-lg text-base text-[hsl(var(--foreground))] outline-none"
								value={maxConcurrentSymbols}
								onChange={(e) =>
									setMaxConcurrentSymbols(parseInt(e.target.value, 10))
								}
							/>
						</div>
					</div>
				)}

				{/* Symbols Input (only for STATIC mode) */}
				{symbolSelectionMode === "STATIC" && (
					<div className="mb-5">
						<label className="text-sm text-[hsl(var(--muted-foreground))] mb-2 block">
							{t("launchStrategyModal.symbolList")}
						</label>
						<input
							type="text"
							className="w-full p-3 bg-[hsl(var(--secondary))] border border-[hsl(var(--border))] rounded-lg text-base text-[hsl(var(--foreground))] placeholder:text-[hsl(var(--muted-foreground))] outline-none transition-all focus:border-[hsl(var(--primary))] focus:ring-1 focus:ring-[hsl(var(--primary))]"
							placeholder={t("launchStrategyModal.symbolPlaceholder")}
							value={symbols}
							onChange={(e) => setSymbols(e.target.value)}
						/>
						<p className="text-xs text-[hsl(var(--muted-foreground))] mt-1">
							{t("launchStrategyModal.separateByCommas")}
						</p>
					</div>
				)}

				{/* Advanced Settings: ML & Regime */}
				<div className="mb-5 p-4 bg-[hsl(var(--secondary)/0.2)] rounded-lg space-y-3">
					<label className="text-sm font-medium text-[hsl(var(--card-foreground))] block">
						{t("launchStrategyModal.advancedSettings", "Advanced Settings")}
					</label>

					<CheckboxOption
						checked={useMlConfirmation}
						onChange={setUseMlConfirmation}
						label={t(
							"launchStrategyModal.enableMlConfirmation",
							"Enable ML Confirmation",
						)}
					/>

					{canUseOracle && (
						<CheckboxOption
							checked={breakevenOnRegimeChange}
							onChange={setBreakevenOnRegimeChange}
							label={t(
								"launchStrategyModal.breakevenOnRegimeChange",
								"Breakeven on Regime Change",
							)}
						/>
					)}
				</div>

				<div className="flex gap-3 mt-6">
					<button
						className="flex-1 py-3 rounded-lg border-none text-sm font-medium bg-[hsl(var(--secondary))] text-[hsl(var(--secondary-foreground))] transition hover:opacity-90"
						onClick={onClose}
					>
						{t("buttons.cancel")}
					</button>
					<button
						className="flex-1 py-3 rounded-lg border-none text-sm font-medium bg-[hsl(var(--primary))] text-[hsl(var(--primary-foreground))] transition hover:opacity-90"
						onClick={handleSubmit}
					>
						{t("launchStrategyModal.launchStrategy")}
					</button>
				</div>
			</div>
		</>
	);
};

// Radio Button Component
const RadioOption = ({
	selected,
	onClick,
	title,
	description,
	highlight = false,
}: {
	selected: boolean;
	onClick: () => void;
	title: string;
	description: string;
	highlight?: boolean;
}) => (
	<div
		className={`p-3 border rounded-lg cursor-pointer transition-all ${
			selected
				? "bg-[hsl(var(--primary)/0.1)] border-[hsl(var(--primary))]"
				: "bg-[hsl(var(--secondary))] border-[hsl(var(--border))]"
		}`}
		onClick={onClick}
	>
		<div className="flex items-center gap-3">
			<div
				className={`w-4 h-4 rounded-full border-2 flex items-center justify-center ${
					selected
						? "border-[hsl(var(--primary))]"
						: "border-[hsl(var(--border))]"
				}`}
			>
				{selected && (
					<div className="w-2 h-2 bg-[hsl(var(--primary))] rounded-full"></div>
				)}
			</div>
			<div className="flex-1">
				<div
					className={`font-medium ${highlight ? "text-orange-600 dark:text-orange-400" : "text-[hsl(var(--card-foreground))]"}`}
				>
					{title}
				</div>
				<div className="text-xs text-[hsl(var(--muted-foreground))]">
					{description}
				</div>
			</div>
		</div>
	</div>
);

// Checkbox Component
const CheckboxOption = ({
	checked,
	onChange,
	label,
}: {
	checked: boolean;
	onChange: (checked: boolean) => void;
	label: string;
}) => (
	<div
		className="flex items-center gap-3 cursor-pointer"
		onClick={() => onChange(!checked)}
	>
		<div
			className={`w-5 h-5 rounded border-2 flex items-center justify-center transition-all ${
				checked
					? "bg-[hsl(var(--primary))] border-[hsl(var(--primary))]"
					: "bg-transparent border-[hsl(var(--border))]"
			}`}
		>
			{checked && (
				<svg
					className="w-3 h-3 text-white"
					fill="none"
					viewBox="0 0 24 24"
					stroke="currentColor"
				>
					<path
						strokeLinecap="round"
						strokeLinejoin="round"
						strokeWidth={3}
						d="M5 13l4 4L19 7"
					/>
				</svg>
			)}
		</div>
		<span className="text-sm text-[hsl(var(--card-foreground))]">{label}</span>
	</div>
);

export default LaunchStrategyModal;
