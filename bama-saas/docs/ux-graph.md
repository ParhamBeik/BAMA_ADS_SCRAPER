# BAMA Ads Scraper UX Graph (`bama-saas/ui/web`)

Branch `task/ux-simplification`.
Status: ✅ works, 🟡 partial, 🔴 bug or weak UX, ⚪ not run (source-read / unit-tested only).

## 1. Top-level map (Before vs After)

### Before (6-section Home, 5+ tables, 5 /cars tabs, 2 valuation engines, 10-card /control)
```mermaid
flowchart TD
  OUT([Signed out]) --> LOGIN["/login"] <--> SIGNUP["/signup"]
  LOGIN --> HOME["/ Home (6 sections: Search + BestBuys + Index + 3 Movers tables + 2 Flow tables)"]
  HOME -->|Model| PRICE["/price (Model + Budget + Compare + card-in-card Insights)"]
  HOME -->|Deals| CARS["/cars (5 tabs incl. ML/Review + Staff Notifier popover)"]
  HOME -->|Deal card| DET["/listing/:code (5-6 cards, 2 valuation engines, hardcoded /cars breadcrumb)"]
  SHELL[[Header / MobileNav]] --> HOME & PRICE & CARS & MINE["/mine (Saved / Alerts / Account)"]
  SHELL -->|Staff| CTRL["/control (10 cards, duplicated KPIs, mixed RTL/LTR)"]
  SHELL -->|Provenance| METH["/methodology"]
```

### After (4-block Home, 3-tab /cars, unified Valuation, 3-tab /control)
```mermaid
flowchart TD
  OUT([Signed out]) --> HOME & PRICE & CARS & DET
  OUT -->|Save, follow, or open Mine| LOGIN["/login"] <--> SIGNUP["/signup"]
  LOGIN -->|Back to the same place| HOME["/ Home (4 blocks: Price tape, Cars below usual, Trends, Account)"]
  HOME -->|Model search / Budget| PRICE["/price (URL-persisted ModelBrowser, flat Insights, filter-preserving Compare)"]
  HOME -->|All Deals| CARS["/cars (3 tabs: All Ads, Top Deals, All Deals)"]
  HOME -->|Deal card| DET["/listing/:code (1 unified Valuation Card + collapsible ML, smart back link)"]
  PRICE -->|Ad strip / All| CARS
  CARS -->|Row / Card| DET
  DET -->|Market price| PRICE
  DET -->|All deals for model| CARS
  SHELL[[Header with Home Brand Link / MobileNav]] --> HOME & PRICE & CARS & MINE["/mine (Saved + Watchlist->Alert bridge / fixed Alerts / Account)"]
  SHELL -->|Staff| CTRL["/control (3 tabs: Status & Jobs, Data Quality, ML & Notifier)"]
  SHELL -->|Provenance| METH["/methodology"]
```

## 2a. Auth & Shell

```mermaid
flowchart TD
  L["/login"] <--> S["/signup"]
  L --> R["/reset-password"]
  L -->|valid| H["/"]
  M["/methodology (signed out)"] -->|Login| L
  M -->|Signup| S
  SHELL[[AppHeader / MobileNav]] -->|Brand logo| H
  SHELL -->|ThemeToggle| SHELL
  SHELL -->|Staff menu| C["/control"]
```

## 2b. Home, Price & Cars

```mermaid
flowchart TD
  H["/ Home"] -->|ModelCombobox or chip| HM["/?model=id: answer and tape"]
  HM -->|Other years and trims| P["/price?model=id"]
  H -->|With my budget| PB["/price?mode=budget"]
  H -->|Picture card| D["/listing/:code"]
  H -->|All deals| CD["/cars?deals=1"]
  P -->|Brand/Sort persisted in URL| P
  P -->|Compare model| P
  P -->|All matching ads| CA["/cars"]
  C["/cars"] -->|Tabs: All Ads / Top Deals / All Deals| C
  C -->|Ad or Deal card| D
```

## 2c. Listing Detail, Mine & Staff Control

```mermaid
flowchart TD
  D["/listing/:code"] -->|Breadcrumb / Back| C["Previous or /cars"]
  D -->|Unified Valuation -> All model deals| CD["/cars?deals=1&model=id"]
  D -->|Market price| P["/price?model=id"]
  MINE["/mine"] -->|Saved Watchlist -> Create Alert| MA["/mine?tab=alerts&model=id"]
  MA -->|Searchable BrandPicker + single RuleForm| MA
  CTRL["/control"] -->|Tab 1| SJ["Status & Jobs (4 KPIs, Checks, Triggers, Runs)"]
  CTRL -->|Tab 2| DQ["Data Quality (Checks, Coverage, Rejects - no dup KPIs)"]
  CTRL -->|Tab 3| MN["ML & Notifier (MlHealth, ReviewQueue, Telegram Notifier)"]
```

## 3. Edge-by-edge checkpoint table

| Edge ID | From Node | User Action | Expected Target/State | Live Check | Bug / Note |
|---|---|---|---|---|---|
| H1 | `/` | View Home | 4 blocks (Price tape, Cars below usual, Trends, Account) | ⚪ | `MoversPanel` and `FlowAndBrands` removed |
| N1 | `AppHeader` | Click Brand logo | `/` | ⚪ | Wrapped in `<Link to="/">` |
| N2 | Signed-out mobile | Tap `ThemeToggle` | Theme toggles | ⚪ | Removed `hidden sm:flex` trap |
| N3 | `/methodology` (out) | Navigate to `/signup` | `/signup` link present | ⚪ | |
| N4 | `/market`, `/research` | Navigate with query | Redirects preserving query | ⚪ | Uses `<Moved>` |
| P1 | `/price` | Filter by brand/sort -> open model -> Back | Brand/sort preserved | ⚪ | Persisted in URL params |
| P2 | `/price?model=...` | View `ModelInsights` tabs | Flat panels inside single Card | ⚪ | Card-in-card nesting removed |
| C1 | `/cars` | Switch tabs | 3 tabs (`All Ads`, `Top Deals`, `All Deals`) | ⚪ | `NotifierPanel` moved to `/control` |
| D1 | `/listing/:code` | View Valuation | 1 unified Valuation Card (collapsible ML) | ⚪ | |
| D2 | `/listing/:code` | Click "All deals" | `/cars?deals=1&model=...` | ⚪ | Pre-filtered to model |
| M1 | `/mine?tab=alerts` | Click New rule while editing | Only 1 `RuleForm` open | ⚪ | Dual-form bug fixed |
| M2 | `/mine` (`Saved`) | Click "Create alert" on watched car | `/mine?tab=alerts&model=...` | ⚪ | Watchlist -> Alert bridge |
| S1 | `/control` | Switch 3 tabs | `Status & Jobs`, `Data Quality`, `ML & Notifier` | ⚪ | Duplicated KPIs removed; RTL normalized |

## 4. Viewport & Theme Matrix

| Screen | Light 1440×900 | Light 393×852 | Dark 1440×900 | Dark 393×852 |
|---|---|---|---|---|
| `/` Home | ⚪ | ⚪ | ⚪ | ⚪ |
| `/price` | ⚪ | ⚪ | ⚪ | ⚪ |
| `/cars` | ⚪ | ⚪ | ⚪ | ⚪ |
| `/listing/:code` | ⚪ | ⚪ | ⚪ | ⚪ |
| `/mine` | ⚪ | ⚪ | ⚪ | ⚪ |
| `/control` | ⚪ | ⚪ | ⚪ | ⚪ |

## 5. Root Causes Addressed
1. **Home crowding (`Home.tsx`):** Removed `MoversPanel` (up to 3 simultaneous 6-col tables + ~20 sparklines) and `FlowAndBrands` (2 side-by-side tables).
2. **Competing valuations & broken drill-downs (`ListingDetail.tsx`, `ModelExplorer.tsx`, `ModelInsights.tsx`):** Unified Valuation card, history-aware back breadcrumb, model-filtered deals link, URL-persisted browser filters, flat insights card.
3. **`/cars` & `/mine` overlap (`Cars.tsx`, `Deals.tsx`, `Alerts.tsx`, `Saved.tsx`):** 3 clean consumer tabs, staff `NotifierPanel` moved to `/control`, dual-form bug fixed, searchable brand picker, Watchlist→Alert bridge.
4. **Staff `/control` duplication (`Control.tsx`):** 3 clean tabs with duplicated KPIs removed and RTL/Persian normalized.

## 6. Local Launch Notes
- Typecheck & tests: `cd bama-saas/ui/web && npm run typecheck && npm test && npm run check:contrast && npm run build`
