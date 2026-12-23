/**
 * One car as a large photo with its price verdict: the picture card of
 * docs/DESIGN.md. The photo leads; only the plate and strip carry colour.
 */
import { useState } from "react";
import { Link } from "react-router-dom";
import { ListingActions } from "@/ui";
import { faCount, faName, trimNote } from "@/format";
import { conditionTag, type Deal } from "./DealCard";
import { PricePlate, PriceStrip, type PriceLabel } from "./PriceParts";

/** The server's verdict as a label. Thin evidence wins over a good verdict. */
export function dealLabel(deal: Pick<Deal, "deal_status" | "usual">): PriceLabel | undefined {
  if (deal.usual?.confidence === "low") return "rare";
  return deal.deal_status === "deal" ? "best" : undefined;
}

export function PictureCard({ deal }: { deal: Deal }) {
  const [failed, setFailed] = useState(false);
  const label = dealLabel(deal);
  // Bama writes «پژو، 206»; the comma belongs to its form, not to the name.
  const title = faName((deal.title || deal.code).replace("،", ""));
  const facts = [
    deal.mileage == null ? null : deal.mileage === 0 ? "صفر کیلومتر" : `${faCount(deal.mileage)} کیلومتر`,
    deal.city_name || null,
    deal.days_listed == null ? null
      : deal.days_listed === 0 ? "آگهی امروز" : `${faCount(deal.days_listed)} روز در فروش`,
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
        {deal.price != null && deal.peer_median ? (
          <PriceStrip price={deal.price} usual={deal.peer_median} band={deal.usual} label={label} />
        ) : null}
        {/* The seller's own explanation for a low price has to be on the card. */}
        {deal.condition_flagged && <p className="pic-warn">توجه: {conditionTag(deal)}</p>}
        <p>{facts}</p>
      </div>
    </article>
  );
}
