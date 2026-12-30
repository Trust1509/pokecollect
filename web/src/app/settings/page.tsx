"use client";
import { useEffect, useState } from "react";
import axios from "axios";
import toast from "react-hot-toast";
import { settingsApi, cardApi, scanApi, pricesApi, catalogApi, dataApi, AppSettings, AppSettingsUpdate, ScanUsage, ScanModelSuggestion } from "@/lib/api";
import { refreshSettings } from "@/lib/useSettings";
import { APP_VERSION } from "@/lib/version";
import { openWhatsNew } from "@/lib/whatsnew";
import { useI18n } from "@/lib/i18n";
import { fehlerText } from "@/lib/fehlerText";
import BottomNavSettings from "@/components/BottomNavSettings";

const SECTION = "bg-pokemon-card rounded-lg p-5 space-y-4";
const LABEL = "block text-gray-400 text-xs mb-1";
const INPUT = "w-full bg-gray-900 border border-gray-700 rounded px-3 py-2 text-white text-sm focus:outline-none focus:border-blue-500";
const TOGGLE_BASE = "relative inline-flex h-6 w-11 items-center rounded-full transition-colors cursor-pointer";

function Toggle({ checked, onChange }: { checked: boolean; onChange: (v: boolean) => void }) {
  return (
    <button
      type="button"
      onClick={() => onChange(!checked)}
      className={`${TOGGLE_BASE} ${checked ? "bg-blue-600" : "bg-gray-600"}`}
    >
      <span className={`inline-block h-4 w-4 rounded-full bg-white shadow transition-transform ${checked ? "translate-x-6" : "translate-x-1"}`} />
    </button>
  );
}

function Field({ label, children, hint }: { label: string; children: React.ReactNode; hint?: string }) {
  // Label umschließt das Feld → implizite Label-Input-Verknüpfung (A11y, #15)
  return (
    <div>
      <label className="block">
        <span className={LABEL}>{label}</span>
        {children}
      </label>
      {hint && <p className="text-gray-600 text-xs mt-1">{hint}</p>}
    </div>
  );
}

function Section({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <div className={SECTION}>
      <h2 className="text-white font-semibold text-sm border-b border-gray-700 pb-2">{title}</h2>
      {children}
    </div>
  );
}

// Secret-Eingabefelder: lokaler State, getrennt von den (maskierten) Settings.
// Leer = gespeicherten Wert behalten; nur ausgefüllte Felder gehen ins PUT.
const EMPTY_SECRETS = {
  cardmarket_app_token: "",
  cardmarket_app_secret: "",
  cardmarket_access_token: "",
  cardmarket_access_secret: "",
  gemini_api_key: "",
  openai_api_key: "",
  openrouter_api_key: "",
  whattrack_api_key: "",
};
type SecretKey = keyof typeof EMPTY_SECRETS;

// Keys, die im Scan-Abschnitt gespeichert werden (Issue #57) – der
// Cardmarket-Speicherknopf lässt sie deshalb aus.
const SCAN_SECRET_KEYS: SecretKey[] = ["gemini_api_key", "openai_api_key", "openrouter_api_key"];

export default function SettingsPage() {
  const { t, lang } = useI18n();
  const [s, setS] = useState<AppSettings | null>(null);
  const [secrets, setSecrets] = useState({ ...EMPTY_SECRETS });
  const [saving, setSaving] = useState(false);
  const [pw, setPw] = useState({ current: "", next: "", confirm: "" });
  const [pwSaving, setPwSaving] = useState(false);
  const [usage, setUsage] = useState<ScanUsage | null>(null);
  const [refreshingPrices, setRefreshingPrices] = useState(false);
  const [syncingCatalog, setSyncingCatalog] = useState(false);
  const [exporting, setExporting] = useState(false);
  const [backingUp, setBackingUp] = useState(false);
  const [restoring, setRestoring] = useState(false);
  const [restoreFile, setRestoreFile] = useState<File | null>(null);
  const [restoreAck, setRestoreAck] = useState(false);
  // Scan-Stufe B (Issue #57): bild-fähige Modell-Vorschläge für die Combobox.
  const [modelList, setModelList] = useState<ScanModelSuggestion[]>([]);
  const [modelSource, setModelSource] = useState<"live" | "curated" | null>(null);
  // Lokaler Bild-Cache (#43): Katalog-Kennzahlen für Status + Größenschätzung.
  const [catalogMeta, setCatalogMeta] = useState<{ total: number; cached_images: number } | null>(null);

  useEffect(() => {
    settingsApi.get().then((r) => setS(r.data)).catch(() => toast.error(t.settings_load_error));
    scanApi.usage().then((r) => setUsage(r.data)).catch(() => {});
    catalogApi.meta().then((r) => setCatalogMeta(r.data)).catch(() => {});
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Modell-Vorschläge laden, sobald ein Cloud-Provider aktiv ist / gewechselt wird.
  const provider = s?.scan_reader_provider;
  useEffect(() => {
    if (!provider || provider === "ocr") { setModelList([]); setModelSource(null); return; }
    let alive = true;
    scanApi.models(provider)
      .then((r) => { if (alive) { setModelList(r.data.models); setModelSource(r.data.source); } })
      .catch(() => { if (alive) { setModelList([]); setModelSource(null); } });
    return () => { alive = false; };
  }, [provider]);

  const save = async (patch: AppSettingsUpdate, clearSecrets: SecretKey[] = []) => {
    if (!s) return;
    setSaving(true);
    try {
      const r = await settingsApi.update(patch);
      setS(r.data);
      // Nach dem Speichern Passwortfelder wieder leeren — die Response ist
      // maskiert, der Klartext bleibt nicht im Formular stehen (Issue #1).
      if (clearSecrets.length) {
        setSecrets((prev) => {
          const next = { ...prev };
          clearSecrets.forEach((k) => { next[k] = ""; });
          return next;
        });
      }
      // Geteilten Einstellungs-Cache invalidieren (useSettings, Issue #14)
      refreshSettings().catch(() => {});
      toast.success(t.settings_saved);
    } catch {
      toast.error(t.form_save_error);
    } finally {
      setSaving(false);
    }
  };

  const set = <K extends keyof AppSettings>(key: K, value: AppSettings[K]) => {
    if (!s) return;
    setS({ ...s, [key]: value });
  };

  const setSecret = (key: SecretKey, value: string) =>
    setSecrets((prev) => ({ ...prev, [key]: value }));

  // Placeholder für Secret-Felder: zeigt den maskierten Bestand ("gesetzt: •••• XXXX")
  const secretPlaceholder = (isSet: boolean, masked: string) =>
    isSet ? t.settings_secret_set_placeholder(masked) : undefined;

  // Scan-Stufe B (Issue #57): Provider + nur die Felder des aktiven Providers
  // speichern; Key nur mitschicken, wenn eingegeben (leer = Bestand behalten).
  const saveScan = () => {
    if (!s) return;
    const patch: AppSettingsUpdate = { scan_reader_provider: s.scan_reader_provider };
    const clear: SecretKey[] = [];
    const withKey = (key: SecretKey) => {
      if (secrets[key] !== "") { patch[key] = secrets[key]; clear.push(key); }
    };
    if (s.scan_reader_provider === "gemini") {
      patch.gemini_model = s.gemini_model;
      patch.gemini_daily_limit = s.gemini_daily_limit;
      withKey("gemini_api_key");
    } else if (s.scan_reader_provider === "openai") {
      patch.openai_model = s.openai_model;
      withKey("openai_api_key");
    } else if (s.scan_reader_provider === "openrouter") {
      patch.openrouter_model = s.openrouter_model;
      withKey("openrouter_api_key");
    }
    save(patch, clear);
  };

  const handlePriceRefresh = async () => {
    setRefreshingPrices(true);
    try {
      await pricesApi.refresh();
      toast.success(t.settings_price_refresh_started);
    } catch {
      toast.error(t.settings_price_refresh_error);
    } finally {
      setRefreshingPrices(false);
    }
  };

  const handleCatalogSync = async () => {
    setSyncingCatalog(true);
    try {
      await catalogApi.sync();
      toast.success(t.settings_catalog_sync_started);
    } catch {
      toast.error(t.settings_catalog_sync_error);
    } finally {
      setSyncingCatalog(false);
    }
  };

  // Downloads: authentifizierter axios-GET (Blob) → createObjectURL →
  // programmatischer a[download]-Klick. Ein nackter <a href> hätte keinen
  // Authorization-Header und liefe in 401 (Issue #17).
  const triggerBlobDownload = (data: Blob, contentDisposition: unknown, fallbackName: string) => {
    const m = String(contentDisposition ?? "").match(/filename="?([^";]+)"?/);
    const url = URL.createObjectURL(data);
    const a = document.createElement("a");
    a.href = url;
    a.download = m?.[1] ?? fallbackName;
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
  };

  const handleExportCsv = async () => {
    setExporting(true);
    try {
      const r = await dataApi.exportCsv();
      triggerBlobDownload(r.data, r.headers["content-disposition"], `pokecollect-export-${new Date().toISOString().slice(0, 10)}.csv`);
    } catch {
      toast.error(t.settings_export_error);
    } finally {
      setExporting(false);
    }
  };

  const handleBackup = async () => {
    setBackingUp(true);
    try {
      const r = await dataApi.backup();
      triggerBlobDownload(r.data, r.headers["content-disposition"], `pokecollect-backup-${new Date().toISOString().slice(0, 10)}.zip`);
    } catch {
      toast.error(t.settings_backup_error);
    } finally {
      setBackingUp(false);
    }
  };

  const handleRestore = async () => {
    if (!restoreFile || !restoreAck) return;
    if (!confirm(t.settings_restore_confirm)) return;
    setRestoring(true);
    try {
      await dataApi.restore(restoreFile);
      toast.success(t.settings_restore_success);
      // Harte Neuladung: alle Caches/Listen spiegeln danach den Backup-Stand.
      setTimeout(() => window.location.reload(), 800);
    } catch (e: unknown) {
      // #147: 409 (andere Aktion läuft / Reste eines Restore) und 503 (Datenbank
      // belegt oder Anweisung abgebrochen) schickt der Server nur auf Deutsch —
      // in der englischen Oberfläche ein eigener Text je Status, in der
      // deutschen der genauere Text des Servers.
      const status = axios.isAxiosError(e) ? e.response?.status : undefined;
      if (lang !== "DE" && (status === 409 || status === 503)) {
        toast.error(status === 409 ? t.settings_restore_conflict : t.settings_restore_busy);
      } else {
        toast.error(fehlerText(e, { fallback: t.settings_restore_error, ungueltig: t.settings_restore_invalid }));
      }
      setRestoring(false);
    }
  };

  const handlePasswordChange = async () => {
    if (pw.next !== pw.confirm) { toast.error(t.settings_pw_mismatch); return; }
    if (pw.next.length < 8) { toast.error(t.settings_pw_too_short); return; }
    setPwSaving(true);
    try {
      await settingsApi.changePassword(pw.current, pw.next);
      setPw({ current: "", next: "", confirm: "" });
      toast.success(t.settings_pw_changed);
    } catch (e: unknown) {
      toast.error(
        fehlerText(e, {
          fallback: t.settings_pw_change_error,
          ungueltig: t.settings_pw_invalid,
          felder: {
            current_password: t.settings_pw_current_invalid,
            new_password: t.settings_pw_new_invalid,
          },
        }),
      );
    } finally {
      setPwSaving(false);
    }
  };

  if (!s) return <div className="text-gray-500 p-8">{t.detail_loading}</div>;

  return (
    <div className="max-w-2xl mx-auto space-y-6">
      <div className="flex items-center justify-between">
        <h1 className="text-2xl font-bold text-white">{t.nav_settings}</h1>
        {/* Wiederöffnen-Weg für die "Was ist neu"-Box (Issue #99): einmal
            gesehen, danach nur noch über diese Versionsnummer erreichbar. */}
        {/* Panel-Nacharbeit (#99, blinde Stimme): Vorher ERSETZTE ein aria-label
            den sichtbaren Text als Accessible Name ("Show what's new in version
            1.9.1" gegen sichtbar "PokéCollect v1.9.1") — das verletzt WCAG 2.5.3
            "Label in Name" (Level A): Sprachsteuerung ("klick PokéCollect v1.9.1")
            greift dann ins Leere. Jetzt bleibt der sichtbare Text Teil des Namens,
            der Zweck steht als title-Tooltip daneben. */}
        <button
          type="button"
          onClick={openWhatsNew}
          title={t.whatsnew_reopen_label(APP_VERSION)}
          className="text-gray-500 text-xs hover:text-gray-300 underline decoration-dotted underline-offset-2"
        >
          PokéCollect v{APP_VERSION}
        </button>
      </div>

      {/* Anzeige */}
      <Section title={`🖼️ ${t.settings_section_display}`}>
        <Field label={t.settings_placeholder_images} hint={t.settings_placeholder_images_hint}>
          <div className="flex items-center gap-3 mt-1">
            <Toggle checked={s.placeholder_images_enabled} onChange={(v) => { set("placeholder_images_enabled", v); save({ placeholder_images_enabled: v }); }} />
            <span className="text-sm text-gray-300">{s.placeholder_images_enabled ? t.settings_enabled : t.settings_disabled}</span>
          </div>
        </Field>
        <Field label={t.settings_cards_per_page}>
          <select value={s.cards_per_page} onChange={(e) => set("cards_per_page", Number(e.target.value))} className={INPUT} style={{ width: "auto" }}>
            {[24, 48, 96, 200].map((n) => <option key={n} value={n}>{n}</option>)}
          </select>
        </Field>
        <Field label={t.settings_default_sort}>
          <select value={s.default_sort} onChange={(e) => set("default_sort", e.target.value)} className={INPUT} style={{ width: "auto" }}>
            <option value="pokedex_nr">{t.filter_sort_pokedex}</option>
            <option value="wert">{t.filter_sort_value}</option>
            <option value="hinzugefuegt_am">{t.filter_sort_added}</option>
          </select>
        </Field>
        <div className="pt-1">
          <button type="button" onClick={() => save({ cards_per_page: s.cards_per_page, default_sort: s.default_sort })} disabled={saving} className="bg-blue-700 text-white text-sm px-4 py-1.5 rounded hover:bg-blue-600 disabled:opacity-50">
            {t.form_save}
          </button>
        </div>
      </Section>

      {/* Navigation: konfigurierbare BottomNav (Issue #34) */}
      <Section title={`🧭 ${t.settings_section_nav}`}>
        <BottomNavSettings />
      </Section>

      {/* Preise */}
      <Section title={`💰 ${t.settings_section_prices}`}>
        <Field label={t.settings_price_update} hint={t.settings_price_update_hint}>
          <div className="flex items-center gap-3 mt-1">
            <Toggle checked={s.price_update_enabled} onChange={(v) => { set("price_update_enabled", v); save({ price_update_enabled: v }); }} />
            <span className="text-sm text-gray-300">{s.price_update_enabled ? t.settings_enabled : t.settings_disabled}</span>
          </div>
        </Field>
        <Field label={t.settings_price_update_hour} hint={t.settings_price_update_hour_hint}>
          <input type="number" min={0} max={23} value={s.price_update_hour} onChange={(e) => set("price_update_hour", Number(e.target.value))} className={INPUT} style={{ width: "80px" }} />
        </Field>
        <Field label={t.settings_price_source}>
          {/* Alt-Wert "current" (früheres UI) zählt als "daily" */}
          <select value={s.price_source === "current" ? "daily" : s.price_source} onChange={(e) => set("price_source", e.target.value)} className={INPUT} style={{ width: "auto" }}>
            <option value="30d_avg">{t.settings_price_source_avg}</option>
            <option value="daily">{t.settings_price_source_current}</option>
          </select>
        </Field>
        <div className="pt-1 flex gap-3 flex-wrap">
          <button type="button" onClick={() => save({ price_update_hour: s.price_update_hour, price_source: s.price_source === "current" ? "daily" : s.price_source })} disabled={saving} className="bg-blue-700 text-white text-sm px-4 py-1.5 rounded hover:bg-blue-600 disabled:opacity-50">
            {t.form_save}
          </button>
          <button type="button" onClick={handlePriceRefresh} disabled={refreshingPrices} className="bg-gray-700 text-white text-sm px-4 py-1.5 rounded hover:bg-gray-600 disabled:opacity-50">
            {t.settings_price_refresh_now}
          </button>
        </div>
      </Section>

      {/* Sammlung */}
      <Section title={`📦 ${t.settings_section_collection}`}>
        {/* Listen entsprechen den Backend-Enums (schemas/card.py) */}
        <Field label={t.settings_default_language}>
          <select value={s.default_language} onChange={(e) => set("default_language", e.target.value)} className={INPUT} style={{ width: "auto" }}>
            {["DE", "EN", "CN", "JP", "FR", "ES", "IT"].map((l) => (
              <option key={l} value={l}>{l}</option>
            ))}
          </select>
        </Field>
        <Field label={t.settings_default_condition}>
          <select value={s.default_condition} onChange={(e) => set("default_condition", e.target.value)} className={INPUT} style={{ width: "auto" }}>
            <option value="">{t.settings_none_option}</option>
            {["Mint", "Near Mint", "Excellent", "Good", "Played"].map((c) => (
              <option key={c} value={c}>{c}</option>
            ))}
          </select>
        </Field>
        <div className="pt-1">
          <button type="button" onClick={() => save({ default_language: s.default_language, default_condition: s.default_condition })} disabled={saving} className="bg-blue-700 text-white text-sm px-4 py-1.5 rounded hover:bg-blue-600 disabled:opacity-50">
            {t.form_save}
          </button>
        </div>
      </Section>

      {/* API-Keys */}
      <Section title={`🔑 ${t.settings_section_api_keys}`}>
        <p className="text-gray-500 text-xs">{t.settings_api_keys_hint}</p>
        <p className="text-gray-600 text-xs">{t.settings_secret_keep_hint}</p>
        <div className="space-y-3">
          <p className="text-gray-400 text-xs font-medium pt-1">Cardmarket (OAuth 1.0a)</p>
          <Field label="App Token">
            <input type="password" value={secrets.cardmarket_app_token} onChange={(e) => setSecret("cardmarket_app_token", e.target.value)} placeholder={secretPlaceholder(s.cardmarket_app_token_set, s.cardmarket_app_token_masked)} className={INPUT} autoComplete="off" />
          </Field>
          <Field label="App Secret">
            <input type="password" value={secrets.cardmarket_app_secret} onChange={(e) => setSecret("cardmarket_app_secret", e.target.value)} placeholder={secretPlaceholder(s.cardmarket_app_secret_set, s.cardmarket_app_secret_masked)} className={INPUT} autoComplete="off" />
          </Field>
          <Field label="Access Token">
            <input type="password" value={secrets.cardmarket_access_token} onChange={(e) => setSecret("cardmarket_access_token", e.target.value)} placeholder={secretPlaceholder(s.cardmarket_access_token_set, s.cardmarket_access_token_masked)} className={INPUT} autoComplete="off" />
          </Field>
          <Field label="Access Secret">
            <input type="password" value={secrets.cardmarket_access_secret} onChange={(e) => setSecret("cardmarket_access_secret", e.target.value)} placeholder={secretPlaceholder(s.cardmarket_access_secret_set, s.cardmarket_access_secret_masked)} className={INPUT} autoComplete="off" />
          </Field>
          <p className="text-gray-400 text-xs font-medium pt-1">WhatTrack (GBP)</p>
          <p className="text-gray-500 text-xs">
            {t.settings_whattrack_hint}{" "}
            <a href="https://whattrack.io/api/" target="_blank" rel="noreferrer" className="text-blue-400 hover:underline">whattrack.io/api</a>
          </p>
          <Field label="API Key">
            <input type="password" value={secrets.whattrack_api_key} onChange={(e) => setSecret("whattrack_api_key", e.target.value)} placeholder={secretPlaceholder(s.whattrack_api_key_set, s.whattrack_api_key_masked)} className={INPUT} autoComplete="off" />
          </Field>
          {/* Ohne Key ist die Anzeige aus; ein leeres Feld heißt oben „behalten". */}
          {s.whattrack_api_key_set && (
            <button type="button" onClick={() => save({ whattrack_api_key: "" }, ["whattrack_api_key"])} disabled={saving} className="text-xs text-gray-500 hover:text-white underline disabled:opacity-50">
              {t.settings_whattrack_remove}
            </button>
          )}
        </div>
        <div className="pt-1">
          <button
            type="button"
            onClick={() => {
              // Nur ausgefüllte Felder PUTen — leer heißt: Bestand behalten.
              const entered = (Object.keys(EMPTY_SECRETS) as SecretKey[])
                .filter((k) => !SCAN_SECRET_KEYS.includes(k) && secrets[k] !== "");
              if (!entered.length) return;
              const patch: AppSettingsUpdate = {};
              entered.forEach((k) => { patch[k] = secrets[k]; });
              save(patch, entered);
            }}
            disabled={saving || (Object.keys(EMPTY_SECRETS) as SecretKey[]).every((k) => SCAN_SECRET_KEYS.includes(k) || secrets[k] === "")}
            className="bg-blue-700 text-white text-sm px-4 py-1.5 rounded hover:bg-blue-600 disabled:opacity-50"
          >
            {t.settings_save_api_keys}
          </button>
        </div>
      </Section>

      {/* Scan: pluggbares Lese-Modell (Issue #57) */}
      <Section title={`📷 ${t.settings_section_scan}`}>
        <Field label={t.settings_scan_provider} hint={t.settings_scan_provider_hint}>
          <select value={s.scan_reader_provider} onChange={(e) => set("scan_reader_provider", e.target.value)} className={INPUT}>
            <option value="gemini">{t.settings_scan_provider_gemini}</option>
            <option value="openai">{t.settings_scan_provider_openai}</option>
            <option value="openrouter">{t.settings_scan_provider_openrouter}</option>
            <option value="ocr">{t.settings_scan_provider_ocr}</option>
          </select>
        </Field>

        {s.scan_reader_provider === "gemini" && (
          <>
            <p className="text-gray-400 text-xs">
              {t.settings_gemini_hint}{" "}
              <a href="https://aistudio.google.com/apikey" target="_blank" rel="noreferrer" className="text-blue-400 hover:underline">aistudio.google.com/apikey</a>
            </p>
            <Field label="Gemini API Key" hint={t.settings_secret_keep_hint}>
              <input type="password" value={secrets.gemini_api_key} onChange={(e) => setSecret("gemini_api_key", e.target.value)} className={INPUT} autoComplete="off" placeholder={secretPlaceholder(s.gemini_api_key_set, s.gemini_api_key_masked) ?? "AIza…"} />
            </Field>
            <Field label={t.settings_gemini_model} hint={t.settings_gemini_model_hint}>
              <input type="text" list="scan-model-suggestions" value={s.gemini_model} onChange={(e) => set("gemini_model", e.target.value)} className={INPUT} placeholder="gemini-2.5-flash" />
            </Field>
            <Field label={t.settings_gemini_daily_limit} hint={t.settings_gemini_daily_limit_hint}>
              <input type="number" min={0} value={s.gemini_daily_limit} onChange={(e) => set("gemini_daily_limit", Number(e.target.value))} className={INPUT} style={{ width: "120px" }} />
            </Field>
          </>
        )}

        {s.scan_reader_provider === "openai" && (
          <>
            <p className="text-gray-400 text-xs">
              <a href="https://platform.openai.com/api-keys" target="_blank" rel="noreferrer" className="text-blue-400 hover:underline">platform.openai.com/api-keys</a>
            </p>
            <Field label="OpenAI API Key" hint={t.settings_secret_keep_hint}>
              <input type="password" value={secrets.openai_api_key} onChange={(e) => setSecret("openai_api_key", e.target.value)} className={INPUT} autoComplete="off" placeholder={secretPlaceholder(s.openai_api_key_set, s.openai_api_key_masked) ?? "sk-…"} />
            </Field>
            <Field label={t.settings_openai_model} hint={t.settings_openai_model_hint}>
              <input type="text" list="scan-model-suggestions" value={s.openai_model} onChange={(e) => set("openai_model", e.target.value)} className={INPUT} placeholder="gpt-4o-mini" />
            </Field>
          </>
        )}

        {s.scan_reader_provider === "openrouter" && (
          <>
            <p className="text-gray-400 text-xs">
              <a href="https://openrouter.ai/keys" target="_blank" rel="noreferrer" className="text-blue-400 hover:underline">openrouter.ai/keys</a>
            </p>
            <Field label="OpenRouter API Key" hint={t.settings_secret_keep_hint}>
              <input type="password" value={secrets.openrouter_api_key} onChange={(e) => setSecret("openrouter_api_key", e.target.value)} className={INPUT} autoComplete="off" placeholder={secretPlaceholder(s.openrouter_api_key_set, s.openrouter_api_key_masked) ?? "sk-or-…"} />
            </Field>
            <Field label={t.settings_openrouter_model} hint={t.settings_openrouter_model_hint}>
              <input type="text" list="scan-model-suggestions" value={s.openrouter_model} onChange={(e) => set("openrouter_model", e.target.value)} className={INPUT} placeholder="google/gemini-2.5-flash" />
            </Field>
          </>
        )}

        {/* Combobox-Vorschläge (bild-fähige Modelle) — Feld bleibt frei tippbar */}
        {s.scan_reader_provider !== "ocr" && (
          <>
            <datalist id="scan-model-suggestions">
              {modelList.map((m) => <option key={m.id} value={m.id}>{m.name}</option>)}
            </datalist>
            {modelSource && modelList.length > 0 && (
              <p className="text-gray-600 text-xs">{t.settings_model_hint(modelList.length, modelSource === "live")}</p>
            )}
          </>
        )}

        <div className="pt-1">
          <button
            type="button"
            onClick={saveScan}
            disabled={saving}
            className="bg-blue-700 text-white text-sm px-4 py-1.5 rounded hover:bg-blue-600 disabled:opacity-50"
          >
            {t.settings_save_scan}
          </button>
        </div>
        {s.scan_reader_provider === "gemini" && usage && (
          <div className="mt-3 border-t border-gray-700 pt-3 text-sm">
            <p className="text-gray-400 text-xs mb-2">{t.settings_gemini_usage(usage.model)}</p>
            <div className="grid grid-cols-2 gap-3">
              <div className="bg-gray-900 rounded p-2">
                <div className="text-gray-500 text-xs">{t.settings_usage_today}</div>
                <div className="text-white">{usage.today.requests} / {usage.limits.rpd}</div>
                <div className="mt-1 h-1.5 bg-gray-700 rounded-full">
                  <div
                    className={`h-full rounded-full ${usage.today.requests >= usage.limits.rpd ? "bg-pokemon-red" : "bg-green-500"}`}
                    style={{ width: `${Math.min(100, (usage.today.requests / usage.limits.rpd) * 100)}%` }}
                  />
                </div>
                <div className="text-gray-500 text-xs mt-0.5">
                  {t.settings_usage_scans_left(Math.max(0, usage.limits.rpd - usage.today.requests))}
                </div>
                <div className="text-gray-400 text-xs mt-1">{t.settings_usage_tokens_today(usage.today.tokens.toLocaleString(t.date_locale))}</div>
              </div>
              <div className="bg-gray-900 rounded p-2">
                <div className="text-gray-500 text-xs">{t.settings_usage_per_scan}</div>
                <div className="text-white">{t.settings_usage_tokens_per_scan(usage.avg_tokens_per_scan.toLocaleString(t.date_locale))}</div>
                <div className="text-gray-400 text-xs mt-1">{t.settings_usage_rpm(usage.rpm_used.toLocaleString(t.date_locale), usage.limits.rpm.toLocaleString(t.date_locale))}</div>
                <div className="text-gray-400 text-xs">{t.settings_usage_tpm(usage.tpm_used.toLocaleString(t.date_locale), usage.limits.tpm.toLocaleString(t.date_locale))}</div>
                <div className="text-gray-500 text-xs mt-1">{t.settings_usage_total(usage.total.requests)}</div>
              </div>
            </div>
            <p className="text-gray-600 text-xs mt-2">
              {t.settings_usage_footnote}
            </p>
          </div>
        )}
      </Section>

      {/* Bilder */}
      <Section title={`🖼️ ${t.settings_section_images}`}>
        <p className="text-gray-400 text-xs">
          {t.settings_images_hint}
        </p>
        <div className="flex gap-3 pt-1 flex-wrap">
          <button
            type="button"
            onClick={async () => {
              try { await cardApi.backfillImages(false); toast.success(t.settings_backfill_started); }
              catch { toast.error(t.settings_backfill_error); }
            }}
            className="bg-blue-700 text-white text-sm px-4 py-1.5 rounded hover:bg-blue-600"
          >
            {t.settings_backfill_missing}
          </button>
          <button
            type="button"
            onClick={async () => {
              if (!confirm(t.settings_backfill_confirm)) return;
              try { await cardApi.backfillImages(true); toast.success(t.settings_backfill_full_started); }
              catch { toast.error(t.settings_backfill_error); }
            }}
            className="bg-gray-700 text-white text-sm px-4 py-1.5 rounded hover:bg-gray-600"
          >
            {t.settings_backfill_all}
          </button>
        </div>
        <p className="text-gray-600 text-xs">{t.settings_backfill_logs_hint} <code>docker logs pokecollect-api-1 -f</code></p>
      </Section>

      {/* Katalog */}
      <Section title={`📚 ${t.settings_section_catalog}`}>
        <p className="text-gray-400 text-xs">{t.settings_catalog_hint}</p>

        {/* Lokaler Bild-Cache (#43) */}
        <Field label={t.settings_catalog_cache_level} hint={t.settings_catalog_cache_level_hint}>
          <select
            value={s.catalog_image_cache_level}
            onChange={(e) => set("catalog_image_cache_level", e.target.value)}
            className={INPUT}
            style={{ width: "auto" }}
          >
            <option value="urls">{t.settings_catalog_cache_urls}</option>
            <option value="owned">{t.settings_catalog_cache_owned}</option>
            <option value="all">
              {t.settings_catalog_cache_all((((catalogMeta?.total ?? 0) * 0.1) / 1000).toFixed(1))}
            </option>
          </select>
        </Field>
        {catalogMeta && (
          <p className="text-gray-600 text-xs">
            {/* #43-Nacharbeit: bei Stufe "owned" ist total (ganzer Katalog)
                nicht die Zielmenge -- "X von Y" waere irrefuehrend, dort nur
                die reine Zahl zeigen; bei "all" bleibt "X von Y". */}
            {s.catalog_image_cache_level === "all"
              ? t.settings_catalog_cache_status(
                  catalogMeta.cached_images.toLocaleString(t.date_locale),
                  catalogMeta.total.toLocaleString(t.date_locale),
                )
              : t.settings_catalog_cache_status_owned(
                  catalogMeta.cached_images.toLocaleString(t.date_locale),
                )}
          </p>
        )}
        <div className="pt-1">
          <button
            type="button"
            onClick={() => save({ catalog_image_cache_level: s.catalog_image_cache_level })}
            disabled={saving}
            className="bg-blue-700 text-white text-sm px-4 py-1.5 rounded hover:bg-blue-600 disabled:opacity-50"
          >
            {t.form_save}
          </button>
        </div>

        <div className="pt-3 border-t border-gray-700">
          <button type="button" onClick={handleCatalogSync} disabled={syncingCatalog} className="bg-blue-700 text-white text-sm px-4 py-1.5 rounded hover:bg-blue-600 disabled:opacity-50">
            {t.settings_catalog_sync_now}
          </button>
        </div>
      </Section>

      {/* Daten: Export / Backup / Restore (Issue #17) */}
      <Section title={`💾 ${t.settings_section_data}`}>
        <p className="text-gray-400 text-xs">{t.settings_data_hint}</p>
        <div className="flex gap-3 pt-1 flex-wrap">
          <button
            type="button"
            onClick={handleExportCsv}
            disabled={exporting}
            className="bg-blue-700 text-white text-sm px-4 py-1.5 rounded hover:bg-blue-600 disabled:opacity-50"
          >
            {exporting ? t.settings_data_busy : t.settings_export_csv}
          </button>
          <button
            type="button"
            onClick={handleBackup}
            disabled={backingUp}
            className="bg-blue-700 text-white text-sm px-4 py-1.5 rounded hover:bg-blue-600 disabled:opacity-50"
          >
            {backingUp ? t.settings_data_busy : t.settings_backup_download}
          </button>
        </div>
        <div className="border-t border-gray-700 pt-3 space-y-3">
          <p className="text-white text-sm font-medium">{t.settings_restore_title}</p>
          <p className="text-gray-500 text-xs">{t.settings_restore_hint}</p>
          <input
            type="file"
            accept=".zip,application/zip"
            onChange={(e) => setRestoreFile(e.target.files?.[0] ?? null)}
            className="block w-full text-sm text-gray-300 file:mr-3 file:rounded file:border-0 file:bg-gray-700 file:px-3 file:py-1.5 file:text-sm file:text-white hover:file:bg-gray-600"
          />
          <label className="flex items-start gap-2 text-sm text-gray-300 cursor-pointer">
            <input
              type="checkbox"
              checked={restoreAck}
              onChange={(e) => setRestoreAck(e.target.checked)}
              className="mt-0.5"
            />
            <span>{t.settings_restore_ack}</span>
          </label>
          <button
            type="button"
            onClick={handleRestore}
            disabled={restoring || !restoreFile || !restoreAck}
            className="bg-pokemon-red text-white text-sm px-4 py-1.5 rounded hover:opacity-90 disabled:opacity-50"
          >
            {restoring ? t.settings_restore_running : t.settings_restore_button}
          </button>
        </div>
      </Section>

      {/* Konto */}
      <Section title={`👤 ${t.settings_section_account}`}>
        <Field label={t.settings_pw_current}>
          <input type="password" value={pw.current} onChange={(e) => setPw((p) => ({ ...p, current: e.target.value }))} className={INPUT} autoComplete="current-password" />
        </Field>
        <Field label={t.settings_pw_new} hint={t.settings_pw_new_hint}>
          <input type="password" value={pw.next} onChange={(e) => setPw((p) => ({ ...p, next: e.target.value }))} className={INPUT} autoComplete="new-password" />
        </Field>
        <Field label={t.settings_pw_confirm}>
          <input type="password" value={pw.confirm} onChange={(e) => setPw((p) => ({ ...p, confirm: e.target.value }))} className={INPUT} autoComplete="new-password" />
        </Field>
        <div className="pt-1">
          <button type="button" onClick={handlePasswordChange} disabled={pwSaving || !pw.current || !pw.next} className="bg-blue-700 text-white text-sm px-4 py-1.5 rounded hover:bg-blue-600 disabled:opacity-50">
            {t.settings_pw_change}
          </button>
        </div>
        <div className="border-t border-gray-700 pt-3">
          <button
            type="button"
            onClick={() => {
              // Token verwerfen → Login-Seite (harte Navigation, frischer State)
              localStorage.removeItem("token");
              window.location.href = "/login";
            }}
            className="bg-gray-700 text-white text-sm px-4 py-1.5 rounded hover:bg-gray-600"
          >
            {t.settings_logout}
          </button>
        </div>
      </Section>
    </div>
  );
}
