/** Sector presets offered when adding a company (GICS sectors + the API's special cases). */
export const SECTOR_PRESETS = [
  "Information Technology",
  "Communication Services",
  "Consumer Discretionary",
  "Consumer Staples",
  "Energy",
  "Financials",
  // "Banks" is special: the API reports net interest income / deposits instead of gross margin.
  "Banks",
  "Health Care",
  "Industrials",
  "Materials",
  "Real Estate",
  "Utilities",
  "Other",
] as const;

/**
 * Chart series colors, validated for CVD separation and contrast on the dark card
 * surface (#0c1028). Assigned in this fixed order; never cycled.
 */
export const SERIES = {
  violet: "#9b5cff",
  cyan: "#1b98cc",
  emerald: "#13a06f",
  magenta: "#c653d6",
} as const;

/** Filing index statuses that mean "still in the pipeline". */
export const PENDING_FILING_STATUSES = new Set(["QUEUED", "PROCESSING", "IN_PROGRESS"]);
