import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { AuthProvider } from "../auth/AuthContext";
import { AppRoutes } from "../App";
import { mockApi, USER, type Handler } from "../test/mockApi";
import { clearSpeechCache } from "../lib/voice";

// Le 1er test du fichier charge toute l'application : sur une machine lente (Docker Desktop, volumes montés) il dépasse
// facilement les 30 s par défaut sans qu'il y ait d'erreur. On laisse 2 minutes à chaque test de ce fichier.
vi.setConfig({ testTimeout: 120000 });

const SECRET_REPLY = "Voici votre devis.";
const OP = "a".repeat(32);

const heldBody = (extra: object = {}) => ({
  error: "Autorisation requise avant d'envoyer ce message à Gemini (Google).",
  code: "grant_required", resumable: true, content_kept: true, provider: "gemini", missing: ["texte_libre", "metier"],
  operation_id: OP, expires_in_seconds: 600, ...extra,
});

function routes(extra: Record<string, Handler> = {}, chat: { current: number | null; private: boolean } = { current: 7, private: false }): Record<string, Handler> {
  return {
    "GET /auth/me": () => ({ body: { user: USER, csrf_token: "tok" } }),
    "GET /chats": () => ({ body: { chats: chat.current ? [{ id: chat.current, title: "Devis", updated_at: "2026-12-09T10:00", message_count: 1 }] : [], current: chat.current, private: chat.private } }),
    "GET /chats/7/messages": () => ({ body: { messages: [] } }),
    "GET /actions/pending": () => ({ body: { actions: [] } }),
    "GET /voice/config": () => ({ body: { enabled: false } }),
    "POST /privacy/grants": () => ({ status: 201, body: { id: 1 } }),
    ...extra,
  };
}

function open(path = "/") {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <AuthProvider>
        <AppRoutes />
      </AuthProvider>
    </MemoryRouter>,
  );
}

async function ask(text = "prépare le devis") {
  await userEvent.type(await screen.findByRole("textbox", { name: "Message" }), text);
  await userEvent.click(screen.getByRole("button", { name: "Envoyer" }));
}

const grantBodies = (calls: { method: string; path: string; body: unknown }[]) =>
  calls.filter((c) => c.method === "POST" && c.path === "/privacy/grants").map((c) => c.body as Record<string, unknown>);

beforeEach(() => {
  window.localStorage.clear();
  clearSpeechCache();
});

describe("Demande d'autorisation dans la conversation", () => {
  it("affiche ce qui doit partir, chez qui, et dit que rien n'a été envoyé", async () => {
    mockApi(routes({ "POST /message": () => ({ status: 409, body: heldBody() }) }));
    open();
    await ask();
    const card = await screen.findByRole("alertdialog");
    expect(within(card).getByText("Votre autorisation est nécessaire")).toBeInTheDocument();
    expect(within(card).getByText(/Gemini \(Google\)/)).toBeInTheDocument();
    expect(within(card).getByText(/Rien n'a été envoyé/)).toBeInTheDocument();
    expect(within(card).getByText("Ce que vous écrivez ou dites")).toBeInTheDocument();
    expect(within(card).getByText("Clients, devis, chantiers, comptabilité")).toBeInTheDocument();
    expect(screen.getByText("prépare le devis")).toBeInTheDocument(); // le message reste affiché
  });

  it("« Autoriser ce message » crée une autorisation par catégorie, puis reprend le message retenu", async () => {
    const { calls } = mockApi(routes({
      "POST /message": () => ({ status: 409, body: heldBody() }),
      [`POST /privacy/held/${OP}/resume`]: () => ({ body: { reply: SECRET_REPLY, chat_id: 7, private: false, pending: [], history_masked: 2 } }),
    }));
    open();
    await ask();
    await userEvent.click(await screen.findByRole("button", { name: "Autoriser ce message" }));
    expect(await screen.findByText(SECRET_REPLY)).toBeInTheDocument();
    expect(grantBodies(calls)).toEqual([
      { provider: "gemini", category: "texte_libre", scope: "message", operation_id: OP },
      { provider: "gemini", category: "metier", scope: "message", operation_id: OP },
    ]);
    const resume = calls.find((c) => c.path === `/privacy/held/${OP}/resume`);
    expect(resume?.body).toEqual({}); // le serveur a gardé le message : le navigateur ne le renvoie pas
    expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument();
    expect(screen.getByRole("note")).toHaveTextContent("2 anciens échanges n'ont pas été partagés");
  });

  it("« Autoriser pour cette conversation » crée des autorisations de conversation", async () => {
    const { calls } = mockApi(routes({
      "POST /message": () => ({ status: 409, body: heldBody({ chat_id: 7 }) }),
      [`POST /privacy/held/${OP}/resume`]: () => ({ body: { reply: SECRET_REPLY, chat_id: 7, private: false, pending: [] } }),
    }));
    open();
    await ask();
    await userEvent.click(await screen.findByRole("button", { name: "Autoriser pour cette conversation" }));
    await screen.findByText(SECRET_REPLY);
    expect(grantBodies(calls).every((b) => b.scope === "conversation" && b.chat_id === 7 && !("operation_id" in b))).toBe(true);
    expect(grantBodies(calls)).toHaveLength(2);
  });

  it("« Annuler » supprime le message retenu et le remet dans le champ, rien n'est perdu", async () => {
    const { calls } = mockApi(routes({
      "POST /message": () => ({ status: 409, body: heldBody() }),
      [`POST /privacy/held/${OP}/cancel`]: () => ({ body: { cancelled: 1 } }),
    }));
    open();
    await ask();
    await userEvent.click(await screen.findByRole("button", { name: "Annuler" }));
    await waitFor(() => expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument());
    expect(calls.some((c) => c.path === `/privacy/held/${OP}/cancel`)).toBe(true);
    expect(screen.getByRole("textbox", { name: "Message" })).toHaveValue("prépare le devis");
    expect(grantBodies(calls)).toEqual([]);
  });

  it("mode privé : aucune autorisation de conversation, et le texte est renvoyé à la reprise", async () => {
    const { calls } = mockApi(routes({
      "POST /message": () => ({ status: 409, body: heldBody({ content_kept: false }) }),
      [`POST /privacy/held/${OP}/resume`]: () => ({ body: { reply: SECRET_REPLY, chat_id: null, private: true, pending: [] } }),
    }, { current: null, private: true }));
    open();
    await ask();
    const card = await screen.findByRole("alertdialog");
    expect(within(card).queryByRole("button", { name: "Autoriser pour cette conversation" })).not.toBeInTheDocument();
    expect(within(card).getByText(/n'a rien gardé de votre message/)).toBeInTheDocument();
    await userEvent.click(within(card).getByRole("button", { name: "Autoriser ce message" }));
    await screen.findByText(SECRET_REPLY);
    expect((calls.find((c) => c.path === `/privacy/held/${OP}/resume`)?.body as { text: string }).text).toBe("prépare le devis");
  });

  it("une autorisation de fichier se donne fichier par fichier, avec les fichiers joints du message", async () => {
    const FILE = "11111111-2222-4333-8444-555555555555";
    const { calls } = mockApi(routes({
      "POST /files": () => ({ status: 201, body: { file: { id: FILE, name: "plan.txt", kind: "text", size: 4 } } }),
      "POST /message": () => ({ status: 409, body: heldBody({ missing: ["fichier"] }) }),
      [`POST /privacy/held/${OP}/resume`]: () => ({ body: { reply: SECRET_REPLY, chat_id: 7, private: false, pending: [] } }),
    }));
    open();
    await userEvent.upload(await screen.findByLabelText("Choisir des fichiers à joindre"), new File(["abcd"], "plan.txt", { type: "text/plain" }));
    await screen.findByText("plan.txt");
    await userEvent.click(await screen.findByRole("button", { name: "Envoyer" }));
    const card = await screen.findByRole("alertdialog");
    expect(within(card).queryByRole("button", { name: "Autoriser pour cette conversation" })).not.toBeInTheDocument();
    await userEvent.click(within(card).getByRole("button", { name: "Autoriser ce message" }));
    await screen.findByText(SECRET_REPLY);
    expect(grantBodies(calls)).toEqual([{ provider: "gemini", category: "fichier", scope: "message", file_id: FILE, operation_id: OP }]);
  });

  it("une erreur lors de l'autorisation s'affiche et ne reprend rien", async () => {
    const { calls } = mockApi(routes({
      "POST /message": () => ({ status: 409, body: heldBody() }),
      "POST /privacy/grants": () => ({ status: 403, body: { error: "Ton niveau de confidentialité n'autorise pas cet envoi.", code: "privacy_blocked" } }),
    }));
    open();
    await ask();
    await userEvent.click(await screen.findByRole("button", { name: "Autoriser ce message" }));
    expect(await within(screen.getByRole("alertdialog")).findByRole("alert")).toHaveTextContent("n'autorise pas");
    expect(calls.some((c) => c.path.endsWith("/resume"))).toBe(false);
  });

  it("Strict : message honnête, aucune carte, et la piste pour changer de niveau", async () => {
    mockApi(routes({ "POST /message": () => ({ status: 403, body: { error: "Ton niveau de confidentialité n'autorise pas cet envoi : rien n'a été envoyé.", code: "privacy_blocked", provider: "gemini", missing: ["texte_libre"] } }) }));
    open();
    await ask();
    expect(await screen.findByRole("alert")).toHaveTextContent("rien n'a été envoyé. Vous pouvez changer de niveau dans Confidentialité.");
    expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument();
  });

  it("interruption incertaine : le message du serveur est montré tel quel, sans carte ni reprise", async () => {
    const error = "FOX a été interrompu pendant l'exécution de « creer_pdf » : le résultat est incertain. Vérifie-le avant de réessayer.";
    mockApi(routes({ "POST /message": () => ({ status: 409, body: { error, code: "operation_uncertain", resumable: false, provider: "gemini", missing: ["metier"], operation_id: OP } }) }));
    open();
    await ask();
    expect(await screen.findByRole("alert")).toHaveTextContent("le résultat est incertain");
    expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument();
  });
});

describe("Lecture à voix haute : autorisation", () => {
  it("propose d'autoriser la lecture dans la conversation, puis invite à réécouter", async () => {
    const api = mockApi(routes({
      "GET /voice/config": () => ({ body: { enabled: true, voice: "Kore", daily_limit: 4000, used: 0 } }),
      "POST /message": () => ({ body: { reply: SECRET_REPLY, chat_id: 7, private: false, pending: [] } }),
    }));
    const base = api.fn;
    const speakBodies: unknown[] = [];
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input) === "/api/voice/speak") {
        speakBodies.push(JSON.parse(String(init?.body)));
        return new Response(JSON.stringify({ error: "Autorisation requise", code: "grant_required", provider: "gemini_tts", missing: ["voix", "texte_libre"], operation_id: OP, chat_id: 7 }), { status: 409 });
      }
      return base(input, init);
    }));
    open();
    await ask();
    await userEvent.click(await screen.findByRole("button", { name: "Écouter la réponse" }));
    const card = await screen.findByRole("alertdialog");
    expect(within(card).getByText(/Gemini, voix \(Google\)/)).toBeInTheDocument();
    expect(within(card).getByText("Lecture à voix haute")).toBeInTheDocument();
    expect(within(card).queryByRole("button", { name: "Autoriser ce message" })).not.toBeInTheDocument();
    await userEvent.click(within(card).getByRole("button", { name: "Autoriser la lecture dans cette conversation" }));
    expect(await screen.findByText(/appuyez de nouveau sur « Écouter »/)).toBeInTheDocument();
    expect(api.calls.filter((c) => c.path === "/privacy/grants").map((c) => c.body)).toEqual([
      { provider: "gemini_tts", category: "voix", scope: "conversation", chat_id: 7 },
      { provider: "gemini_tts", category: "texte_libre", scope: "conversation", chat_id: 7 },
    ]);
    expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument();
  });
});

describe("Autorisations actives et suivi des envois (page Confidentialité)", () => {
  const settings = {
    enforcement_active: false, enforcement_notice: "Pas encore appliquées.", level: "protege",
    levels: [], default_level: "protege", preferred_provider: null, provider_choices: [], notification_detail: "discret",
    consent: { current_version: 1, version: 1, at: "2026-12-01T10:00:00+01:00", read: true, notice: "Information." }, block_all: false,
  };
  const grant = (over: object = {}) => ({ id: 3, provider: "gemini", category: "metier", scope: "conversation", chat_id: 7, file_id: null, created_at: "2026-12-09T10:00:00+01:00", expires_at: "2026-12-09T22:00:00+01:00", ...over });

  function page(extra: Record<string, Handler> = {}) {
    return mockApi({
      "GET /auth/me": () => ({ body: { user: USER, csrf_token: "tok" } }),
      "GET /privacy/settings": () => ({ body: settings }),
      "GET /privacy/info": () => ({ body: { enforcement_active: false, providers: [], declared: { gemini_tier: "", groq_zdr: false, note: "" }, tracking: { active: true, notice: "Chaque envoi est noté ici." }, categories: [] } }),
      "GET /privacy/grants": () => ({ body: { grants: [grant()], held: [{ operation_id: OP, chat_id: null, provider: "gemini_tts", missing: ["voix"], created_at: "2026-12-09T10:00:00+01:00", expires_at: "2026-12-09T10:10:00+01:00", kind: "voice" }] } }),
      "GET /privacy/sends?limit=20": () => ({ body: { sends: [{ at: "2026-12-09T10:00:00+01:00", provider: "gemini", label: "Gemini (Google)", categories: ["texte_libre", "metier"], outcome: "observed_allowed", outcome_label: "envoyé (aucune règle appliquée)", segments: 2, applied: false }] } }),
      ...extra,
    });
  }

  it("liste les autorisations, les demandes en attente et les derniers envois, sans contenu", async () => {
    page();
    open("/confidentialite");
    const active = await screen.findByRole("region", { name: "Autorisations actives" });
    expect(await within(active).findByText("Clients, devis, chantiers, comptabilité")).toBeInTheDocument();
    expect(within(active).getByText(/Toute la conversation/)).toBeInTheDocument();
    expect(within(active).getByText(/Lecture à voix haute → Gemini, voix/)).toBeInTheDocument();
    const sends = screen.getByRole("region", { name: "Derniers envois" });
    expect(await within(sends).findByText(/envoyé \(aucune règle appliquée\)/)).toBeInTheDocument();
    expect(within(sends).getByText(/Ce que vous écrivez ou dites, Clients/)).toBeInTheDocument();
  });

  it("retire une autorisation, tout de suite", async () => {
    let grants = [grant()];
    const { calls } = page({
      "GET /privacy/grants": () => ({ body: { grants, held: [] } }),
      "DELETE /privacy/grants/3": () => { grants = []; return { body: { revoked: 1 } }; },
    });
    open("/confidentialite");
    await userEvent.click(await screen.findByRole("button", { name: /Retirer l'autorisation : Clients/ }));
    expect(await screen.findByText("Aucune autorisation active.")).toBeInTheDocument();
    expect(calls.some((c) => c.method === "DELETE" && c.path === "/privacy/grants/3")).toBe(true);
  });

  it("« Tout retirer » demande une confirmation avant d'agir", async () => {
    let grants = [grant()];
    const { calls } = page({
      "GET /privacy/grants": () => ({ body: { grants, held: [] } }),
      "POST /privacy/grants/revoke-all": () => { grants = []; return { body: { revoked: 1 } }; },
    });
    open("/confidentialite");
    await userEvent.click(await screen.findByRole("button", { name: "Tout retirer" }));
    expect(calls.some((c) => c.path === "/privacy/grants/revoke-all")).toBe(false);
    await userEvent.click(screen.getByRole("button", { name: "Oui, tout retirer" }));
    expect(await screen.findByText("Aucune autorisation active.")).toBeInTheDocument();
  });

  it("annule une demande en attente", async () => {
    const { calls } = page({ [`POST /privacy/held/${OP}/cancel`]: () => ({ body: { cancelled: 1 } }) });
    open("/confidentialite");
    await userEvent.click(await screen.findByRole("button", { name: "Annuler cette demande" }));
    await waitFor(() => expect(calls.some((c) => c.path === `/privacy/held/${OP}/cancel`)).toBe(true));
  });
});
