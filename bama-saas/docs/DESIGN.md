# Design guide for the public pages

Parham picked this look on 2026-12-23 from three finished samples. Every public page follows it.

**In one line: the ruler's information, shown the showroom's way.** The price and its place among
similar ads come first and are exact. Cars are shown large, and each page is a few clear, full-width
sections.

The mix is drawn: Parham approved the front, list and car pages on 2026-12-23, and the front page and
the one-car page are built from that drawing. This guide was corrected where real data proved it wrong. The parts live in `ui/web/src/components/PriceParts.tsx` and `PictureCard.tsx`, and
their colours in the two `:root` blocks of `styles.css`.

## Rules that never change

1. **The price comes from similar ads.** Show the range, the number of ads and the confidence with it.
   A learned (AI) estimate is optional, small, and never replaces that price.
2. **These are asking prices.** Never write "sale price" or "sold for". The footer says so on every page.
3. **Cheaper is on the right, dearer on the left**, in every range, tape and strip. Time runs the
   other way: past on the left, today on the right.
4. **Colour never speaks alone.** A verdict always has its word.
5. **Too little data is shown, not hidden.** It gets a wide hatched range and «داده کم», and never a
   good or expensive badge.
6. **Browsing is open.** Only saving and price news ask for an account, at the moment of the tap.
7. **Numbers and short tags on the screen, sentences behind a tap** («چطور می‌دانیم؟»).

## The five price labels

The server decides the label. The page never works it out from a percentage, because a normal gap
is different for every group of cars.

| Label | Colour | When |
| --- | --- | --- |
| خیلی خوب | best | The deal board calls it a deal |
| خوب | good | The verdict is `below`, but it is not a deal |
| معمول بازار | fair | The verdict is `inline` |
| کمی گران | high | The verdict is `above` |
| گران | over | `above` by at least twice the group's own band. The API does not send this yet; until it does, use «کمی گران» |
| داده کم | rare | `price_range.confidence` is `low` |

«داده کم» wins over every other label. If there is no range at all, show no label.

A price that is probably not the car's full price (a down payment, a wrong trim, far under every
similar ad) gets no label and no gap in words. The warning takes their place, because «خیلی خوب» on a
down payment is the worst thing a page could say.

## Colours

`light-dark(light, dark)` values. Text on a filled label is white in light and `#141414` in dark.

| Name | Light | Dark | Used for |
| --- | --- | --- | --- |
| bg | `#ffffff` | `#191a1c` | page |
| ink | `#141414` | `#f3f2ee` | text, main button |
| soft | `#5c5c58` | `#b3b1aa` | second line |
| rule | `#dcdbd5` | `#3a3b3e` | thin lines |
| panel | `#f4f3ee` | `#232427` | photo frame, first section, trends |
| deep | `#141414` | `#2b2c30` | the account section, with white text |
| tape | `#ffd60a` | `#e9c100` | the price tape, the logo |
| tape ink | `#17150a` | `#17150a` | everything on the tape |
| needle | `#c4001a` | `#c4001a` | this car on the tape |
| best | `#00713f` | `#3ecf8a` | label |
| good | `#3f7d14` | `#9bd35c` | label |
| fair | `#4b5563` | `#b9c0c9` | label |
| high | `#b04a00` | `#ffa25c` | label |
| over | `#b9121b` | `#ff7b78` | label |
| rare | `#6a4c93` | `#c9abf0` | label, hatching |

Yellow belongs to the price tape. Do not use it for buttons, warnings or decoration. Every text colour
above measures at least 4.5:1 on `bg` and `panel`; `npm run check:contrast` must keep passing.

## Type and numbers

- One typeface: Vazirmatn, already served by the app. Weight 900 for headings and prices, 700 for
  labels, 400 to 500 for the rest.
- Sizes: page title 32 to 58 px, section title 22 to 30 px, price on a card at least 19 px, body
  16 px, smallest text 13 px.
- Persian digits in everything a visitor reads, with `٫` for decimals and `٬` for thousands:
  «۲٫۶۴ میلیارد», «۵۴٬۰۰۰ کیلومتر». Today the app prints prices in Latin digits; that changes page by
  page. Staff pages may keep Latin digits.
- Add a right-to-left mark after a Latin trim (`TU5`, `XU7P`), or the comma and year after it jump.

## The parts

- **Price plate.** The label word on its colour, joined to the price in one outlined box. The same
  plate on cards, rows and the car page.
- **Price tape.** A full-width yellow ruler with real prices at the ticks. One dot is one similar ad,
  the shaded part is the middle half of them, and the red needle is this car. One tape per page.
  The ruler stretches to reach this car, up to one more width of the range on that side. Past that the
  needle stops at the edge and the line under the tape says the car is off the ruler. The needle's label
  takes the place of the middle half's label, so the line under the tape says the middle half in words.
- One unit word is enough for a range when both ends share it («۱٫۴۷ تا ۱٫۶۳ میلیارد»). Across a billion each
  end says its own («۸۵۰ میلیون تا ۱٫۷۲ میلیارد»), and the ruler counts in billions («۰٫۸»).
  The front page has no needle, because no car is chosen there. A model mixes trims and years, so its
  tape shows one like-for-like group: a trustworthy range first, then used cars, then the most ads.
- **Price strip.** The small version, on every car card: the middle half as a bar, the usual price as
  a line, this car as a coloured mark, and the gap in words. All strips in one list share one scale, from
  20% under the usual price to 20% over it, said once under the cards. The gap in words stays at the
  right edge and never follows the mark, which cut it off in narrow cards. With «داده کم» there is no
  strip, because a gap in percent is the confident number that rule 5 forbids.
- **Picture card.** From the showroom: a large photo across the card, then name, trim and year, the
  plate, the strip, and one line with mileage, city and days on sale. The save button sits on the
  photo. The card has a thin border, and stays white (or dark); only the plate and the strip carry the verdict's colour.
- **Price steps.** A stepped line of this ad's price since the first day we saw it. The first and last
  prices are always labelled, the ones between only when there is room, and the full list is behind a tap.
  Prices can go down and up again, so the heading says «۲ بار ارزان‌تر شده» only when every change was
  down, and «۲ بار تغییر قیمت» when they were mixed. With one price there is no line.
- **Days on sale.** One bar against the usual number of days for the model. Bama restarts its own date
  when a seller renews an ad, so count from the earlier of Bama's date and our first sight. «معمول» is the
  day by which half of the model's ads had left Bama. Never call that "sold".
- **Model trend.** One line from our first day of data, 14 Tir 1405, until a full year exists. The
  heading names that start, never "a year". It shows the change in percent, because the index follows
  like-for-like prices and has no single price at its ends. With too few ads, say so instead.

Photos are the seller's own. The drawings in the samples were stand-ins. With no photo, show the
quiet panel with the model's name, never a picture of another car. The front page's large photo is one
real ad from the group on the tape, says so, and opens that ad. Without one, its space closes.

## Pages

Strangers need four pages. Everything personal stays on one page behind the account.

| Page | Sections, in order |
| --- | --- |
| Front `/` | «این خودرو چند می‌ارزد؟» with search beside a large photo, and the tape · cars below the usual price, as picture cards · trend of popular models since our data began · what an account is for |
| Cars `/cars` | filters and sorting · picture cards |
| One car `/listing/:code` | large photo with name and trim · plate, gap in words, warnings, facts, «دیدن آگهی در باما» and save · the tape · price steps, days on sale, model trend · the seller's own words and the other facts · similar cars · following cars like this one |
| One model `/price` | the tape · trend · its cars |

What today's pages become:

| Today | Decision | Why |
| --- | --- | --- |
| All cars, top deals, all deals | Merge into one list | Three tabs over the same cars; the plate and a filter do the job |
| Price page before a model is chosen | Merge into the front page search | It is a second way to browse models |
| Budget mode | Merge into the car filters | It is a price filter |
| Compare models | Remove | Similar cars answer the question sooner |
| Table or cards switch | Remove | One good list per screen size |
| How we calculate | Shorten | Notes sit beside the price they explain, plus one short page linked in the footer |
| AI estimate on the car page | Optional | It returns only after a model passes its check |
| Saved, alerts, account | Keep | Already one page |
| Staff page | Keep | Hidden from visitors |

Old addresses must keep redirecting, as they do now. Removing a page is its own pull request.

## Layout

- Content is at most 1200 px wide. The tape and coloured sections run edge to edge.
- One idea per section, with 30 to 56 px of space above and below, and one heading that states the
  finding («۲ بار ارزان‌تر شده»), not the topic («تاریخچه قیمت»).
- Cards: three in a row on desktop, one on a phone. The front page shows six, and four on a phone. The
  car page's four similar cars share one row; on a phone their photo sits beside the text, without the strip.
- Corners are 6 to 8 px. No shadows and no gradients.
- On a phone (393 px) nothing scrolls sideways except filter chips, and buttons are at least 44 px high.
- Light and dark are both finished designs. Check every page in both, at 1280 px and 393 px.

## A car that is no longer for sale

Its page still opens. A box above the price says it has left Bama and when we last saw it. Why it left is
our guess and is worded as one. The days on sale stop at the day it left.

## Left out on purpose

The showroom's drawn landscape, speedometer, road signs and coloured card backgrounds, the
newspaper's headlines, a second typeface, and any number that cannot say how many ads it came from.
