/**
 * One car as a large photo with its price verdict: the picture card of
 * docs/DESIGN.md. The photo leads; only the plate and strip carry colour.
 */
import { useState } from "react";
import { Link } from "react-router-dom";
import { ListingActions } from "@/ui";
import { faCount, faName, trimNote } from "@/format";
import { conditionTag, DEAL_REASON, type Deal } from "./DealCard";
import { priceLabel, PricePlate, PriceStrip, type PriceLabel } from "./PriceParts";

/** Board reasons that doubt the price itself, not only the bargain. */
const DOUBTS = ["beyond_spread", "suspect_misfiled"];
export const priceDoubted = (reasons?: string[]) => (reasons ?? []).some((r) => DOUBTS.includes(r));

/** The server's verdict as a label, the same one the car's own page shows. */
export function dealLabel(deal: Pick<Deal, "deal_status" | "deal_reasons" | "usual">): PriceLabel | undefined {
  return priceLabel({
    thin: deal.usual?.confidence === "low",
    doubtful: priceDoubted(deal.deal_reasons),
    deal: deal.deal_status === "deal",
    verdict: deal.usual?.verdict,
  });
}

export function PictureCard({ deal }: { deal: Deal }) {
  const [failed, setFailed] = useState(false);
  const label = dealLabel(deal);
  // Bama writes «پژو، 206»; the comma belongs to its form, not to the name.
  const title = faName((deal.title || deal.code).replace("،", ""));
  const usual = deal.usual?.median ?? deal.peer_median;
  // Bama restarts its own count when a seller renews the ad; ours does not.
  const days = deal.days_listed == null ? deal.age_days : Math.max(deal.days_listed, deal.age_days ?? 0);
  const facts = [
    deal.mileage == null ? null : deal.mileage === 0 ? "صفر کیلومتر" : `${faCount(deal.mileage)} کیلومتر`,
    deal.city_name || null,
    days == null ? null : days <= 0 ? "آگهی امروز" : `${faCount(days)} روز در فروش`,
  ].filter(Boolean).join("، ");
  return (
    <article className="pic-card">
      <div className="pic-photo">
        {deal.image_url && !failed
          ? <img src={deal.image_url} alt="" loading="lazy" decoding="async" onError={() => setFailed(true)} />
          : <span>{title}</span>}
        <ListingActions code={deal.code} compact name={deal.title} />
      </div>
      <div className="pic-body">
        <h3><Link to={`/listing/${deal.code}`}>{title}</Link></h3>
        <p>{[faName(trimNote(deal.title, deal.variant_name)), faName(deal.year)].filter(Boolean).join("، ")}</p>
        {deal.price != null && <PricePlate price={deal.price} label={label} />}
        {/* Too few similar ads: a gap in percent would be the confident number. */}
        {deal.price != null && usual && label !== "rare" ? (
          <PriceStrip price={deal.price} usual={usual} band={deal.usual} label={label} />
        ) : null}
        {/* The seller's own explanation for a low price has to be on the card. */}
        {deal.condition_flagged && <p className="pic-warn">توجه: {conditionTag(deal)}</p>}
        {deal.deal_status === "check" && Boolean(deal.deal_reasons?.length) && (
          <p className="pic-warn">بررسی کنید: {deal.deal_reasons!.map((r) => DEAL_REASON[r] ?? r).join("، ")}</p>
        )}
        <p>{facts}</p>
      </div>
    </article>
  );
}
