"use client";
import { useEffect, useState } from "react";
import { pricesApi, UkPrices as UkPricesData } from "@/lib/api";
import { useI18n } from "@/lib/i18n";
import { useSettings } from "@/lib/useSettings";

// Britische Preise in Pfund von WhatTrack: nur Anzeige, ohne API-Key unsichtbar.
// `version` ist der Bearbeitungsstand der Karte: nach dem Speichern neu fragen.
export default function UkPrices({ cardId, version }: { cardId: number; version?: string }) {
  const { t } = useI18n();
  const { settings } = useSettings();
  const enabled = settings?.whattrack_api_key_set ?? false;
  const [data, setData] = useState<UkPricesData | null>(null);

  useEffect(() => {
    setData(null);
    if (!enabled) return;
    let alive = true;
    pricesApi.uk(cardId)
      .then((r) => { if (alive) setData(r.data); })
      .catch(() => { if (alive) setData({ status: "unavailable", stand: null, preise: [] }); });
    return () => { alive = false; };
  }, [cardId, version, enabled]);

  // Kein Key, noch keine Antwort oder keine sichere Zuordnung → kein leerer Kasten.
  if (!enabled || !data || data.status === "off") return null;
  if (data.status === "ok" && !data.preise.length) return null;

  const pounds = new Intl.NumberFormat(t.date_locale, { style: "currency", currency: "GBP" });
  const stand = data.stand ? new Date(data.stand) : null;
  const message =
    data.status === "invalid_key" ? t.uk_prices_invalid_key
    : data.status === "limit_reached" ? t.uk_prices_limit_reached
    : data.status === "unavailable" ? t.uk_prices_unavailable
    : null;

  return (
    <div className="mt-4 bg-pokemon-card rounded-lg p-4">
      <h2 className="text-gray-300 font-medium mb-3">{t.uk_prices_title}</h2>
      {message ? (
        <p className="text-gray-500 text-sm">{message}</p>
      ) : (
        <ul className="space-y-1.5 text-sm">
          {data.preise.map((p) => (
            <li key={p.ausfuehrung} className="flex items-baseline justify-between gap-3">
              <span className="text-gray-400">{p.ausfuehrung}</span>
              <span className="text-white font-medium">
                {pounds.format(p.wert_gbp)}
                <span className="ml-2 text-gray-500 text-xs font-normal">
                  {p.grundlage === "uk_sales" ? t.uk_prices_basis_uk_sales : t.uk_prices_basis_estimate}
                </span>
              </span>
            </li>
          ))}
        </ul>
      )}
      <p className="mt-3 text-gray-500 text-xs">
        <a href="https://whattrack.io" target="_blank" rel="noreferrer" className="text-blue-400 hover:underline">{t.uk_prices_by}</a>
        {!message && stand && !Number.isNaN(stand.getTime()) && (
          <> · {t.uk_prices_as_of(stand.toLocaleDateString(t.date_locale))}</>
        )}
      </p>
    </div>
  );
}
