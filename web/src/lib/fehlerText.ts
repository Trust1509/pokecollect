// Fehlertext aus einer API-Antwort für einen Toast (#131, Abschnitt Web).
//
// FastAPI liefert `detail` in zwei Formen: als TEXT (HTTPException im Handler,
// z. B. „Aktuelles Passwort falsch") oder als LISTE von Objekten
// (Validierungsfehler aus dem Schema, 422 — z. B. Passwort über 4096 Bytes).
// Die Einstellungsseite (Passwortwechsel, Wiederherstellung) behauptete vorher
// per Typ-Zusicherung „detail ist ein Text" und reichte die Liste an
// toast.error weiter. Eine Liste von Objekten ist kein gültiges React-Kind:
// React warf (Fehler #31), und die ganze Seite zeigte nur noch
// „Application error". Diese Funktion prüft `detail` selbst, liefert einen
// Text und wirft nicht.
//
// Die Listeneinträge (Pydantic-Meldungen wie „String should have at most …",
// teils englisch, teils mit „Value error, "-Vorspann) gehen bewusst NICHT roh
// ins UI: Der Aufrufer gibt übersetzte Texte je Feld mit (DE und EN, i18n.tsx).
// GRENZE: Ein Text-`detail` geht roh durch — die eigenen Texte des Backends
// sind deutsch (auch im EN-UI), Standardtexte von Starlette englisch („Not
// Found") —, außer der Aufrufer schaltet das ab (`textDurchreichen: false`, so
// am Login).

export type FehlerTexte = {
  /** Keine verwertbare Angabe in der Antwort (Netzfehler, 500 ohne `detail`). */
  fallback: string;
  /**
   * `detail` ist eine Liste, aber kein Eintrag passt zu einem Text aus
   * `felder` — oder `detail` ist ein Text und `textDurchreichen` ist `false`.
   */
  ungueltig: string;
  /**
   * Feldname (letztes Element von `loc`, z. B. "new_password") → übersetzter
   * Text. Gilt nur für Längen- und Wertfehler (Pydantic-Typen in
   * FELD_FEHLERARTEN); ein fehlendes Feld oder ein falscher Typ ergibt
   * `ungueltig` — sonst nennte der Feldtext einen Grund, den es nicht gab.
   */
  felder?: Record<string, string>;
  /** Text-`detail` des Servers anzeigen (Standard: ja). Am Login: nein. */
  textDurchreichen?: boolean;
};

// Gemessen am laufenden Backend (#131), NUR für die Passwort- und Namensfelder
// von Login und Passwortwechsel: Passwort über 4096 Zeichen → "string_too_long";
// über 4096 Bytes, NUL oder einzelnes Surrogat → "value_error" (Validatoren in
// backend/app/schemas/_validators.py). In anderen Schemas heißt "value_error"
// etwas anderes (z. B. „Feld darf nicht null sein"): Ein neuer Aufrufer mit
// `felder` prüft erst, ob sein Feldtext zu diesen Arten passt.
const FELD_FEHLERARTEN = new Set(["string_too_long", "value_error"]);

function detailAus(fehler: unknown): unknown {
  if (typeof fehler !== "object" || fehler === null) return undefined;
  const antwort = (fehler as { response?: unknown }).response;
  if (typeof antwort !== "object" || antwort === null) return undefined;
  const daten = (antwort as { data?: unknown }).data;
  if (typeof daten !== "object" || daten === null) return undefined;
  return (daten as { detail?: unknown }).detail;
}

function feldTextAus(eintrag: unknown, felder: Record<string, string>): string | undefined {
  if (typeof eintrag !== "object" || eintrag === null) return undefined;
  const art = (eintrag as { type?: unknown }).type;
  if (typeof art !== "string" || !FELD_FEHLERARTEN.has(art)) return undefined;
  const loc = (eintrag as { loc?: unknown }).loc;
  if (!Array.isArray(loc) || loc.length === 0) return undefined;
  const feld: unknown = loc[loc.length - 1];
  if (typeof feld !== "string" || !Object.prototype.hasOwnProperty.call(felder, feld)) return undefined;
  const text: unknown = felder[feld];
  return typeof text === "string" && text !== "" ? text : undefined;
}

export function fehlerText(fehler: unknown, texte: FehlerTexte): string {
  // Auch `ungueltig` geht nur als Text zurück (Panel #135): Ein Objekt dort
  // wäre wieder ein ungültiges React-Kind. Ist es keiner, gilt der Fallback.
  try {
    const detail = detailAus(fehler);
    if (typeof detail === "string" && detail.trim() !== "") {
      if (texte.textDurchreichen !== false) return detail;
      const ungueltig: unknown = texte.ungueltig;
      if (typeof ungueltig === "string") return ungueltig;
    } else if (Array.isArray(detail)) {
      if (texte.felder) {
        for (const eintrag of detail) {
          const text = feldTextAus(eintrag, texte.felder);
          if (text !== undefined) return text;
        }
      }
      const ungueltig: unknown = texte.ungueltig;
      if (typeof ungueltig === "string") return ungueltig;
    }
  } catch {
    // Ein Fehlerobjekt mit werfendem Getter o. Ä. — kein Grund, die Seite zu verlieren.
  }
  // Auch der Fallback wird nur im `try` gelesen (Panel #135): `texte` mit
  // werfendem Getter oder `null` statt der Texte würfe sonst hier. Heutige
  // Aufrufer übergeben Literale; das ist ein Netz, kein Weg. Was dann bleibt,
  // ist ein leerer Text: Der Toast zeigt sein Fehlersymbol, und die Funktion
  // braucht keinen eigenen Wortlaut, der in einer Sprache fehlen könnte.
  try {
    const fallback: unknown = texte.fallback;
    if (typeof fallback === "string") return fallback;
  } catch {
    // siehe oben
  }
  return "";
}
