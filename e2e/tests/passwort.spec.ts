import { expect, test, type Page } from "@playwright/test";

import { T, token } from "./helfer";

/**
 * #131 (Abschnitt Web), Nacharbeit aus dem Panel zu PR #135: Was die
 * Oberfläche zeigt, wenn der Server ein Passwort ablehnt.
 *
 * Vorher (Web von main, Backend mit #130), von Hand im Browser gemessen:
 *  - Passwortwechsel mit übergroßem Passwort: Der 422-Körper trägt `detail` als
 *    LISTE, die Seite reichte sie an toast.error, React warf (Fehler #31), und
 *    die ganze Seite zeigte nur noch „Application error".
 *  - Login mit übergroßem Passwort: „Server nicht erreichbar", obwohl der
 *    Server mit 422 antwortete.
 *
 * Der Passwortwechsel schickt ein FALSCHES aktuelles Passwort. Das übergroße
 * neue lehnt schon das Schema ab (422), vor der Prüfung des aktuellen. Fiele
 * diese Grenze weg, endete der Aufruf an der Prüfung des aktuellen Passworts
 * (400): Der Test würde rot, und der gemeinsame Zugang bliebe, wie er ist.
 */

const ZU_LANG = "a".repeat(4097); // 4097 Bytes, eins über der Grenze von passlib
const LOGIN = "/api/v1/auth/login";
const PASSWORTWECHSEL = "/api/v1/settings/change-password";

/** Die Antwort auf den POST an `pfad` — nicht die auf einen CORS-Preflight. */
function postAntwort(page: Page, pfad: string) {
  return page.waitForResponse((r) => r.url().endsWith(pfad) && r.request().method() === "POST");
}

/**
 * Der Browser beantwortet den Login selbst, mit `status` und `detail`. Das Web
 * ruft die API über eine andere Adresse, deshalb mit CORS-Köpfen und einem
 * eigenen Zweig für den Preflight. Ginge die Anfrage doch an den Server, käme
 * 401 („Anmeldung fehlgeschlagen"), und die Statusprüfung im Test würde rot.
 */
async function loginAbfangen(page: Page, status: number, detail: unknown) {
  await page.route(`**${LOGIN}`, async (route) => {
    const kopf = route.request().headers();
    const cors = {
      "access-control-allow-origin": kopf["origin"] ?? "*",
      "access-control-allow-methods": "POST, OPTIONS",
      "access-control-allow-headers": kopf["access-control-request-headers"] ?? "content-type",
    };
    if (route.request().method() === "OPTIONS") {
      await route.fulfill({ status: 204, headers: cors });
      return;
    }
    await route.fulfill({
      status,
      headers: { ...cors, "content-type": "application/json" },
      body: JSON.stringify({ detail }),
    });
  });
}

test.describe("Login: abgelehntes Passwort", () => {
  test.use({ storageState: { cookies: [], origins: [] } });

  test("422: fester Text statt „Server nicht erreichbar“", async ({ page }) => {
    await page.goto("/login");
    await page.locator('input[type="password"]').fill(ZU_LANG);
    const antwort = postAntwort(page, LOGIN);
    await page.getByRole("button", { name: T.anmelden }).click();

    // Voraussetzung: Das Backend lehnt ab (#130), mit `detail` als Liste. Steht
    // hier etwas anderes, liegt der Fehler nicht in der Anzeige.
    const a = await antwort;
    expect(a.status()).toBe(422);
    expect(Array.isArray((await a.json()).detail), "`detail` ist keine Liste").toBe(true);
    await expect(page.getByText(T.login_pw_ungueltig)).toBeVisible();
    await expect(page.getByText(T.login_nicht_erreichbar)).toHaveCount(0);
    await expect(page).toHaveURL(/\/login/);
  });

  test("422 mit Text-`detail`: fester Text, kein Servertext", async ({ page }) => {
    // Am Login geht ein Text des Servers nicht ins UI (`textDurchreichen: false`
    // in login/page.tsx). Die eigenen 422 des Backends tragen eine Liste; ein
    // Text kommt etwa von einem Proxy davor, deshalb hier abgefangen.
    const servertext = "Servertext-130";
    await loginAbfangen(page, 422, servertext);

    await page.goto("/login");
    await page.locator('input[type="password"]').fill("beliebig-130");
    const antwort = postAntwort(page, LOGIN);
    await page.getByRole("button", { name: T.anmelden }).click();

    expect((await antwort).status()).toBe(422);
    await expect(page.getByText(T.login_abgelehnt)).toBeVisible();
    await expect(page.getByText(servertext)).toHaveCount(0);
  });

  test("429: eigener Text statt „Fehler auf dem Server“", async ({ page }) => {
    // Das Backend begrenzt den Login selbst nicht, ein Proxy davor kann es.
    await loginAbfangen(page, 429, "Too Many Requests");

    await page.goto("/login");
    await page.locator('input[type="password"]').fill("beliebig-130");
    const antwort = postAntwort(page, LOGIN);
    await page.getByRole("button", { name: T.anmelden }).click();

    expect((await antwort).status()).toBe(429);
    await expect(page.getByText(T.login_zu_viele)).toBeVisible();
    await expect(page).toHaveURL(/\/login/);
  });
});

test.describe("Passwortwechsel: abgelehntes Passwort", () => {
  test("422: Toast, die Seite bleibt stehen", async ({ page, request }) => {
    const seitenfehler: string[] = [];
    page.on("pageerror", (fehler) => seitenfehler.push(fehler.message));

    await page.goto("/settings");
    await page.getByLabel(T.pw_aktuell, { exact: true }).fill("falsch-130-aktuell");
    await page.getByLabel(T.pw_neu, { exact: true }).fill(ZU_LANG);
    await page.getByLabel(T.pw_bestaetigen, { exact: true }).fill(ZU_LANG);
    const antwort = postAntwort(page, PASSWORTWECHSEL);
    await page.getByRole("button", { name: T.pw_aendern }).click();

    // Voraussetzung: 422 aus dem Schema, `detail` als LISTE — genau die Form,
    // an der die Seite vorher abstürzte.
    const a = await antwort;
    expect(a.status()).toBe(422);
    expect(Array.isArray((await a.json()).detail), "`detail` ist keine Liste").toBe(true);
    await expect(page.getByText(T.pw_neu_ungueltig)).toBeVisible();
    await expect(page.getByText(T.anwendungsfehler)).toHaveCount(0);
    // Die Seite steht noch: Das Formular ist da und bedienbar.
    await expect(page.getByRole("button", { name: T.pw_aendern })).toBeEnabled();
    expect(seitenfehler, "Fehler beim Rendern der Seite").toEqual([]);

    // Der Zugang gilt weiter: Anmeldung über die API mit dem bekannten Passwort.
    await token(request);
  });
});
