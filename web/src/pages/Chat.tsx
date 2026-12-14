import { useCallback, useEffect, useRef, useState, type ChangeEvent, type FormEvent } from "react";
import { ApiError, api } from "../api/client";
import { describeError } from "../api/errors";
import type { ChatsResponse, ChatSummary, GrantRequest, HistoryMessage, MessageResponse, PendingAction } from "../api/types";
import { AttachmentTray, BubbleFiles, toBubbleFile, type BubbleFile } from "../components/AttachmentTray";
import { CameraDialog } from "../components/CameraDialog";
import { GrantCard } from "../components/GrantCard";
import { Icon } from "../components/Icon";
import { Markdown } from "../components/Markdown";
import { useDictation } from "../lib/dictation";
import { startBargeIn } from "../lib/bargein";
import { parseConfirmation } from "../lib/confirmation";
import { ACCEPT, canUseWebcam, hasTouchCamera } from "../lib/attachments";
import { useAttachments } from "../lib/useAttachments";
import { useVoice } from "../lib/voice";
import { grantRequestFrom } from "../lib/grants";
import logo from "../assets/fox-logo.png";

const REPLY_TIMEOUT_MS = 60_000; // le serveur coupe à 120 s ; on abandonne avant
const SLOW_HINT_MS = 10_000;

type ActionState = "open" | "working" | "confirmed" | "cancelled";

interface ChatAction extends PendingAction {
  state: ActionState;
}

interface Bubble {
  id: string;
  role: "user" | "assistant";
  text: string;
  files?: BubbleFile[];
  actions?: ChatAction[];
  masked?: number; // anciens échanges non partagés avec le fournisseur
}

/** Message d'erreur affichable ; le niveau Strict dit comment en sortir. */
function withStrictHint(e: unknown): string {
  const message = describeError(e);
  return e instanceof ApiError && e.code === "privacy_blocked" ? `${message} Vous pouvez changer de niveau dans Confidentialité.` : message;
}

let localId = 0;
const nextId = () => `local-${++localId}`;

function chatTitle(chat: ChatSummary): string {
  return chat.title?.trim() || "Conversation";
}

function formatDay(iso: string): string {
  const date = new Date(iso);
  return Number.isNaN(date.getTime()) ? "" : date.toLocaleDateString("fr-FR", { day: "numeric", month: "short" });
}

export function Chat() {
  const [chats, setChats] = useState<ChatSummary[]>([]);
  const [activeId, setActiveId] = useState<number | null>(null);
  const [privateMode, setPrivateMode] = useState(false);
  const [bubbles, setBubbles] = useState<Bubble[]>([]);
  const [text, setText] = useState("");
  const [sending, setSending] = useState(false);
  const [slow, setSlow] = useState(false);
  const [error, setError] = useState("");
  const [lastText, setLastText] = useState("");
  const [lastFiles, setLastFiles] = useState<BubbleFile[]>([]);
  const [grantRequest, setGrantRequest] = useState<GrantRequest | null>(null);
  const heldFiles = useRef<string[]>([]);
  const attach = useAttachments();
  const fileInput = useRef<HTMLInputElement | null>(null);
  const photoInput = useRef<HTMLInputElement | null>(null);
  const [camera, setCamera] = useState(false);
  const [showList, setShowList] = useState(false);
  const endRef = useRef<HTMLDivElement | null>(null);
  const [voiceEnabled, setVoiceEnabled] = useState(false);
  const [voiceSpeed, setVoiceSpeed] = useState(1);
  const awaiting = useRef<{ bubbleId: string; actionId: string } | null>(null);
  const [voiceMode, setVoiceMode] = useState(false);
  const [listenId, setListenId] = useState<string | null>(null);
  const voiceModeRef = useRef(false);
  const mainRef = useRef<HTMLElement | null>(null);
  const sendRef = useRef<(message: string) => Promise<void>>(async () => undefined);
  const decideRef = useRef<(bubbleId: string, actionId: string, accept: boolean, spoken?: boolean) => Promise<void>>(async () => undefined);
  const voice = useVoice(voiceSpeed);
  const [bargeIn, setBargeIn] = useState(() => {
    try {
      return window.localStorage.getItem("fox_barge_in") !== "0";
    } catch {
      return true;
    }
  });
  const interruptRef = useRef<() => void>(() => undefined);
  const dictation = useDictation((spoken) => {
    // En conversation orale, ce qui est dit part tout de suite ; sinon, le texte attend dans le champ.
    if (voiceModeRef.current) {
      const pending = awaiting.current;
      awaiting.current = null;
      const verdict = pending ? parseConfirmation(spoken) : null;
      if (pending && verdict) void decideRef.current(pending.bubbleId, pending.actionId, verdict === "yes", true);
      else void sendRef.current(spoken); // ni oui ni non : c'est un message ordinaire (l'action reste en attente)
    } else setText((current) => (current.trim() ? `${current.trim()} ${spoken}` : spoken));
  });

  const title = chats.find((c) => c.id === activeId);

  const refreshChats = useCallback(async () => {
    const data = await api<ChatsResponse>("/chats");
    setChats(data.chats);
    setPrivateMode(data.private);
    return data;
  }, []);

  const loadMessages = useCallback(async (chatId: number) => {
    const data = await api<{ messages: HistoryMessage[] }>(`/chats/${chatId}/messages`);
    const history: Bubble[] = data.messages.map((m) => ({ id: m.id, role: m.role, text: m.text ?? "", files: m.files?.length ? m.files.map(toBubbleFile) : undefined }));
    // Les actions encore en attente (le rechargement de la page ne doit pas les faire disparaître).
    try {
      const open = await api<{ actions: PendingAction[] }>("/actions/pending");
      if (open.actions.length > 0) {
        history.push({
          id: nextId(),
          role: "assistant",
          text: open.actions.length > 1 ? "Ces actions attendent toujours votre confirmation :" : "Cette action attend toujours votre confirmation :",
          actions: open.actions.map((p) => ({ ...p, state: "open" as const })),
        });
      }
    } catch {
      // Sans cette liste, la conversation reste utilisable.
    }
    setBubbles(history);
  }, []);

  // Au premier affichage : la liste des conversations, puis la conversation active s'il y en a une.
  useEffect(() => {
    let cancelled = false;
    refreshChats()
      .then(async (data) => {
        if (cancelled || data.current === null) return;
        setActiveId(data.current);
        await loadMessages(data.current);
      })
      .catch((e: unknown) => {
        if (!cancelled) setError(describeError(e));
      });
    return () => {
      cancelled = true;
    };
  }, [refreshChats, loadMessages]);

  useEffect(() => {
    let cancelled = false;
    api<{ enabled: boolean; speed?: number }>("/voice/config")
      .then((data) => {
        if (cancelled) return;
        setVoiceEnabled(data.enabled === true);
        if (typeof data.speed === "number") setVoiceSpeed(data.speed);
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, []);

  // Le logo vibre au rythme du volume de la voix : le niveau (0 à 1) est copié dans une variable CSS.
  useEffect(() => {
    const el = mainRef.current;
    if (!el || voice.state !== "playing") {
      el?.style.setProperty("--voice-level", "0");
      return;
    }
    let raf = 0;
    const tick = () => {
      el.style.setProperty("--voice-level", voice.levelRef.current.toFixed(3));
      el.style.setProperty("--voice-tone", voice.toneRef.current.toFixed(3));
      el.style.setProperty("--voice-beat", voice.beatRef.current.toFixed(3));
      raf = requestAnimationFrame(tick);
    };
    raf = requestAnimationFrame(tick);
    return () => {
      cancelAnimationFrame(raf);
      el.style.setProperty("--voice-level", "0");
      el.style.setProperty("--voice-beat", "0");
    };
  }, [voice.state, voice.levelRef, voice.toneRef, voice.beatRef]);

  // Interruption : pendant que FOX parle en conversation orale, le micro surveille la voix de l'utilisateur.
  interruptRef.current = () => {
    voice.stop();
    setListenId(null);
    dictation.start();
  };
  useEffect(() => {
    if (!(voiceMode && bargeIn && voice.state === "playing")) return;
    let cancelled = false;
    let stop: (() => void) | undefined;
    void startBargeIn(() => interruptRef.current()).then((fn) => {
      if (cancelled) fn();
      else stop = fn;
    });
    return () => {
      cancelled = true;
      stop?.();
    };
  }, [voiceMode, bargeIn, voice.state]);

  function toggleBargeIn() {
    const next = !bargeIn;
    setBargeIn(next);
    try {
      window.localStorage.setItem("fox_barge_in", next ? "1" : "0");
    } catch {
      // réglage non mémorisé : sans importance
    }
  }

  useEffect(() => {
    endRef.current?.scrollIntoView?.({ block: "end" });
  }, [bubbles, sending]);

  async function openChat(chatId: number) {
    setError("");
    setShowList(false);
    try {
      await api(`/chats/${chatId}/open`, { method: "POST" });
      setActiveId(chatId);
      setPrivateMode(false);
      await loadMessages(chatId);
    } catch (e) {
      setError(describeError(e));
    }
  }

  async function newChat() {
    setError("");
    setShowList(false);
    try {
      const data = await api<{ chat_id: number }>("/chats", { method: "POST" });
      setActiveId(data.chat_id);
      setBubbles([]);
      setPrivateMode(false);
    } catch (e) {
      setError(describeError(e));
    }
  }

  async function removeChat(chatId: number) {
    setError("");
    try {
      await api(`/chats/${chatId}`, { method: "DELETE" });
      if (chatId === activeId) {
        setActiveId(null);
        setBubbles([]);
      }
      await refreshChats();
    } catch (e) {
      setError(describeError(e));
    }
  }

  async function togglePrivate() {
    setError("");
    try {
      const data = await api<{ private: boolean }>("/private", { method: "POST", body: { on: !privateMode } });
      setPrivateMode(data.private);
      if (data.private) setBubbles([]);
    } catch (e) {
      setError(describeError(e));
    }
  }

  /** Affiche la réponse du serveur (message normal ou message repris après une autorisation). */
  async function showReply(data: MessageResponse, sentFiles: BubbleFile[], userBubbleId: string | null) {
    setPrivateMode(data.private);
    if (data.chat_id !== null) setActiveId(data.chat_id);
    if (data.private && sentFiles.length > 0) {
      // Mode privé : le serveur n'a rien gardé, les fichiers de la bulle ne sont plus téléchargeables.
      setBubbles((current) => current.map((b) => (userBubbleId !== null && b.id === userBubbleId ? { ...b, files: b.files?.map((f) => ({ ...f, id: undefined })) } : b)));
    }
    const bubbleId = nextId();
    setBubbles((current) => [
      ...current,
      {
        id: bubbleId,
        role: "assistant",
        text: data.reply,
        files: data.files?.length ? data.files.map(toBubbleFile) : undefined,
        actions: data.pending.map((p) => ({ ...p, state: "open" as const })),
        masked: data.history_masked && data.history_masked > 0 ? data.history_masked : undefined,
      },
    ]);
    setLastText("");
    setLastFiles([]);
    void refreshChats().catch(() => undefined);
    if (voiceModeRef.current) {
      // Conversation orale : FOX répond à voix haute, puis écoute de nouveau.
      // Une seule action en attente : il la lit en entier et attend un « oui » ou un « non » à voix haute.
      const single = data.pending.length === 1 ? data.pending[0] : null;
      const spoken = single
        ? `${data.reply} ${single.summary}. Dites oui pour confirmer, ou non pour annuler.`
        : data.reply;
      const finished = await voice.play(spoken);
      if (finished && voiceModeRef.current && (data.pending.length === 0 || single)) {
        if (single) awaiting.current = { bubbleId, actionId: single.id };
        dictation.start();
      }
    }
  }

  async function send(message: string, sentFiles: BubbleFile[] = []) {
    const clean = message.trim();
    if ((!clean && sentFiles.length === 0) || sending) return;
    setError("");
    setSending(true);
    setSlow(false);
    setLastText(clean);
    setLastFiles(sentFiles);
    setText("");
    const userBubbleId = nextId();
    setBubbles((current) => [...current, { id: userBubbleId, role: "user", text: clean, files: sentFiles.length ? sentFiles : undefined }]);

    const controller = new AbortController();
    const abort = window.setTimeout(() => controller.abort(), REPLY_TIMEOUT_MS);
    const slowTimer = window.setTimeout(() => setSlow(true), SLOW_HINT_MS);
    try {
      const body: { text: string; chat_id?: number; voice?: boolean; files?: string[] } = { text: clean };
      const ids = sentFiles.flatMap((f) => (f.id ? [f.id] : []));
      if (ids.length > 0) body.files = ids;
      if (voiceModeRef.current) body.voice = true; // FOX répond court, fait pour être dit à voix haute
      if (activeId !== null && !privateMode) body.chat_id = activeId;
      const data = await api<MessageResponse>("/message", { method: "POST", body, signal: controller.signal });
      await showReply(data, sentFiles, userBubbleId);
    } catch (e) {
      const request = grantRequestFrom(e);
      if (request) {
        // Rien n'est parti : FOX attend votre autorisation (le message reste affiché, rien n'est perdu).
        heldFiles.current = sentFiles.flatMap((f) => (f.id ? [f.id] : []));
        setGrantRequest(request);
      } else {
        // Le message a peut-être été traité : on garde le texte pour « Réessayer » sans le perdre.
        setError(withStrictHint(e));
      }
    } finally {
      window.clearTimeout(abort);
      window.clearTimeout(slowTimer);
      setSending(false);
      setSlow(false);
    }
  }

  /** Les autorisations sont données : le serveur reprend le message retenu (en mode privé, le texte est renvoyé d'ici). */
  async function resumeHeld(request: GrantRequest) {
    setGrantRequest(null);
    setError("");
    setSending(true);
    try {
      const body = request.contentKept ? {} : { text: lastText, files: heldFiles.current, voice: voiceModeRef.current };
      const data = await api<MessageResponse>(`/privacy/held/${request.operation_id}/resume`, { method: "POST", body });
      await showReply(data, lastFiles, null);
      setLastText("");
      setLastFiles([]);
    } catch (e) {
      const again = grantRequestFrom(e);
      if (again) setGrantRequest(again);
      else setError(withStrictHint(e));
    } finally {
      setSending(false);
    }
  }

  function cancelHeld() {
    setGrantRequest(null);
    setText(lastText); // le message annulé revient dans le champ : rien n'est perdu, rien n'est envoyé
    setLastText("");
    setLastFiles([]);
    setBubbles((current) => (current.length && current[current.length - 1].role === "user" ? current.slice(0, -1) : current));
  }

  async function decide(bubbleId: string, actionId: string, accept: boolean, spoken = false) {
    const update = (state: ActionState) =>
      setBubbles((current) =>
        current.map((b) =>
          b.id === bubbleId
            ? { ...b, actions: b.actions?.map((a) => (a.id === actionId ? { ...a, state } : a)) }
            : b,
        ),
      );
    if (awaiting.current?.actionId === actionId) awaiting.current = null;
    setError("");
    update("working");
    try {
      const data = await api<{ reply: string }>(`/actions/${actionId}/${accept ? "confirm" : "cancel"}`, { method: "POST" });
      update(accept ? "confirmed" : "cancelled");
      setBubbles((current) => [...current, { id: nextId(), role: "assistant", text: data.reply }]);
      if (spoken && voiceModeRef.current) {
        const finished = await voice.play(data.reply);
        if (finished && voiceModeRef.current) dictation.start();
      }
    } catch (e) {
      update("open");
      setError(describeError(e));
      if (spoken && voiceModeRef.current) dictation.start();
    }
  }

  sendRef.current = send;
  decideRef.current = decide;

  function toggleVoiceMode() {
    if (voiceMode) {
      awaiting.current = null;
      voiceModeRef.current = false;
      setVoiceMode(false);
      voice.stop();
      dictation.stop();
      return;
    }
    voiceModeRef.current = true;
    setVoiceMode(true);
    dictation.start();
  }

  async function listen(bubble: Bubble) {
    if (listenId === bubble.id) {
      voice.stop();
      setListenId(null);
      return;
    }
    setListenId(bubble.id);
    await voice.play(bubble.text);
    setListenId((current) => (current === bubble.id ? null : current));
  }

  const lastAssistantIndex = bubbles.map((b) => b.role).lastIndexOf("assistant");

  function onSubmit(event: FormEvent) {
    event.preventDefault();
    if (attach.busy) return;
    const sent: BubbleFile[] = attach.ready.map((i) => ({ name: i.name, kind: i.kind ?? "text", size: i.size, id: i.id, url: i.previewUrl }));
    attach.release();
    void send(text, sent);
  }

  function onPicked(event: ChangeEvent<HTMLInputElement>) {
    const picked = Array.from(event.target.files ?? []);
    event.target.value = ""; // permet de rechoisir le même fichier
    if (picked.length > 0) attach.add(picked);
  }

  function takePhoto() {
    // Téléphone : l'appareil photo s'ouvre directement. Ordinateur : la webcam, sinon le choix d'un fichier.
    if (hasTouchCamera() || !canUseWebcam()) photoInput.current?.click();
    else setCamera(true);
  }

  return (
    <div className="chat-layout">
      <section className={`chat-list${showList ? " open" : ""}`} aria-label="Conversations">
        <div className="chat-list-head">
          <h2>Conversations</h2>
          <button type="button" className="primary small" onClick={() => void newChat()}>
            Nouvelle
          </button>
        </div>
        <div className="chat-items">
          {chats.length === 0 && <p className="muted small-text">Aucune conversation enregistrée.</p>}
          {chats.map((chat) => (
            <div key={chat.id} className={`chat-item${chat.id === activeId ? " on" : ""}`}>
              <button type="button" className="chat-open" onClick={() => void openChat(chat.id)}>
                <span className="chat-name">{chatTitle(chat)}</span>
                <span className="chat-meta">
                  {formatDay(chat.updated_at)} · {chat.messages} message{chat.messages > 1 ? "s" : ""}
                </span>
              </button>
              <button
                type="button"
                className="icon-btn subtle"
                aria-label={`Supprimer la conversation ${chatTitle(chat)}`}
                onClick={() => void removeChat(chat.id)}
              >
                <Icon name="trash" size={18} />
              </button>
            </div>
          ))}
        </div>
        <div className="private-box">
          <div className="private-row">
            <strong>Mode privé</strong>
            <button
              type="button"
              role="switch"
              aria-checked={privateMode}
              aria-label="Mode privé"
              className={`switch${privateMode ? " on" : ""}`}
              onClick={() => void togglePrivate()}
            />
          </div>
          <span>En mode privé, rien n'est enregistré : ni historique, ni mémoire.</span>
        </div>
      </section>

      <main className="chat-main" ref={mainRef}>
        <header className="chat-head">
          <button type="button" className="icon-btn list-toggle" aria-label="Conversations" onClick={() => setShowList((v) => !v)}>
            <Icon name="list" />
          </button>
          <h1>{privateMode ? "Mode privé" : title ? chatTitle(title) : "Nouvelle conversation"}</h1>
          {privateMode && <span className="pill">Rien n'est enregistré</span>}
        </header>

        <div className="messages" aria-live="polite">
          {bubbles.length === 0 && !sending && (
            <div className="empty">
              <img src={logo} alt="" width={72} />
              <p>Que puis-je faire pour vous ?</p>
              <span>Demandez un rendez-vous, une tâche, un devis ou un e-mail.</span>
            </div>
          )}
          {bubbles.map((bubble, index) =>
            bubble.role === "user" ? (
              <div key={bubble.id} className="bubble user">
                {bubble.files && <BubbleFiles files={bubble.files} />}
                {bubble.text}
              </div>
            ) : (
              <div
                key={bubble.id}
                className={`assistant${voice.state === "playing" && (listenId ? listenId === bubble.id : voiceMode && index === lastAssistantIndex) ? " speaking" : ""}`}
              >
                <img src={logo} alt="FOX" width={32} />
                <div className="assistant-body">
                  <div className="bubble-text"><Markdown text={bubble.text} /></div>
                  {bubble.files && <BubbleFiles files={bubble.files} />}
                  {bubble.masked ? (
                    <span className="muted small-text" role="note">
                      {bubble.masked === 1 ? "1 ancien échange n'a pas été partagé" : `${bubble.masked} anciens échanges n'ont pas été partagés`} avec le fournisseur (autorisation manquante).
                    </span>
                  ) : null}
                  {voiceEnabled && bubble.text && (
                    <button
                      type="button"
                      className="listen-btn"
                      aria-label={listenId === bubble.id ? "Arrêter la lecture" : "Écouter la réponse"}
                      disabled={voice.state === "loading" && listenId === bubble.id}
                      onClick={() => void listen(bubble)}
                    >
                      <Icon name={listenId === bubble.id && voice.state !== "idle" ? "stop" : "speaker"} size={16} />
                      {listenId === bubble.id && voice.state === "loading" ? "Préparation…" : listenId === bubble.id && voice.state === "playing" ? "Arrêter" : "Écouter"}
                    </button>
                  )}
                  {bubble.actions?.map((action) => (
                    <ActionCard key={action.id} action={action} onDecide={(accept) => void decide(bubble.id, action.id, accept)} />
                  ))}
                </div>
              </div>
            ),
          )}
          {sending && (
            <div className="assistant" role="status">
              <img src={logo} alt="FOX" width={32} />
              <div className="assistant-body">
                <div className="thinking">
                  FOX réfléchit<span className="dots" aria-hidden="true"><i /><i /><i /></span>
                </div>
                {slow && <span className="muted small-text">Cela prend plus de temps que d'habitude…</span>}
              </div>
            </div>
          )}
          <div ref={endRef} />
        </div>

        {voice.grantRequest && (
          <GrantCard
            request={voice.grantRequest}
            chatId={privateMode ? null : activeId}
            kind="voice"
            onAuthorized={() => { voice.clearGrantRequest(); setError("Autorisation enregistrée : appuyez de nouveau sur « Écouter »."); }}
            onCancelled={voice.clearGrantRequest}
          />
        )}

        {grantRequest && (
          <GrantCard
            request={grantRequest}
            fileIds={heldFiles.current}
            chatId={privateMode ? null : activeId}
            kind="message"
            onAuthorized={(r) => resumeHeld(r)}
            onCancelled={cancelHeld}
          />
        )}

        {error && (
          <div className="banner-error inline" role="alert">
            <Icon name="alert" />
            <span>{error}</span>
            {(lastText || lastFiles.length > 0) && (
              <button type="button" className="link-btn" onClick={() => void send(lastText, lastFiles)}>
                Réessayer
              </button>
            )}
          </div>
        )}

        <form className="composer" onSubmit={onSubmit} aria-label="Écrire à FOX">
          {(voiceMode || voice.state !== "idle") && (
            <div className={`voice-stage${voice.state === "playing" ? " speaking" : ""}`} role="status">
              <img className="voice-logo" src={logo} alt="" width={56} />
              <span>
                {voice.state === "loading"
                  ? voiceMode ? "FOX prépare sa réponse…" : "FOX prépare sa voix…"
                  : voice.state === "playing" ? "FOX parle…"
                  : sending ? "FOX réfléchit…"
                  : dictation.listening ? "Je vous écoute, parlez…" : "Conversation orale active"}
              </span>
              {voiceMode && (
                <button
                  type="button"
                  className="listen-btn"
                  aria-pressed={bargeIn}
                  title="Avec un casque, vous pouvez couper la parole à FOX. Sans casque, désactivez si FOX s'interrompt tout seul."
                  onClick={toggleBargeIn}
                >
                  Interruption : {bargeIn ? "oui" : "non"}
                </button>
              )}
              {voice.state !== "idle" && (
                <button type="button" className="listen-btn" aria-label="Couper la voix" onClick={() => { voice.stop(); setListenId(null); }}>
                  <Icon name="stop" size={16} /> Couper
                </button>
              )}
            </div>
          )}
          <AttachmentTray items={attach.items} onRemove={attach.remove} />
          {attach.notice && <span className="banner error" role="alert">{attach.notice}</span>}
          <div className="composer-box">
            <button type="button" className="attach-btn" aria-label="Joindre un fichier" title="Joindre un fichier" onClick={() => fileInput.current?.click()}>
              <Icon name="paperclip" />
            </button>
            <button type="button" className="attach-btn" aria-label="Prendre une photo" title="Prendre une photo" onClick={takePhoto}>
              <Icon name="camera" />
            </button>
            <input ref={fileInput} type="file" className="sr-only" tabIndex={-1} aria-label="Choisir des fichiers à joindre" multiple accept={ACCEPT} onChange={onPicked} />
            <input ref={photoInput} type="file" className="sr-only" tabIndex={-1} aria-label="Prendre une photo avec l'appareil" accept="image/*" capture="environment" onChange={onPicked} />
            <label htmlFor="message" className="sr-only">
              Message
            </label>
            <input
              id="message"
              type="text"
              placeholder="Écrivez à FOX…"
              autoComplete="off"
              maxLength={4000}
              value={text}
              onChange={(e) => setText(e.target.value)}
            />
            {dictation.supported && voiceEnabled && (
              <button
                type="button"
                className={voiceMode ? "voice-toggle on" : "voice-toggle"}
                aria-label={voiceMode ? "Arrêter la conversation orale" : "Démarrer la conversation orale"}
                aria-pressed={voiceMode}
                onClick={toggleVoiceMode}
              >
                <Icon name="wave" />
              </button>
            )}
            {dictation.supported && (
              <button
                type="button"
                className={dictation.listening ? "mic on" : "mic"}
                aria-label={dictation.listening ? "Arrêter la dictée" : "Dicter un message"}
                aria-pressed={dictation.listening}
                onClick={() => (dictation.listening ? dictation.stop() : dictation.start())}
              >
                <Icon name="mic" />
              </button>
            )}
            <button type="submit" className="send" aria-label="Envoyer" disabled={sending || attach.busy || (!text.trim() && attach.ready.length === 0)}>
              <Icon name="send" />
            </button>
          </div>
          {dictation.problem && <span className="banner error" role="alert">{dictation.problem}</span>}
          {voice.problem && <span className="banner error" role="alert">{voice.problem}</span>}
          <span className="muted small-text">Les actions importantes demandent toujours votre confirmation. Photos, PDF, Word, Excel et archives .zip peuvent être joints.</span>
        </form>
      </main>
      {camera && (
        <CameraDialog
          onClose={() => setCamera(false)}
          onCapture={(file) => {
            setCamera(false);
            attach.add([file]);
          }}
        />
      )}
    </div>
  );
}

function ActionCard({ action, onDecide }: { action: ChatAction; onDecide: (accept: boolean) => void }) {
  const done = action.state === "confirmed" || action.state === "cancelled";
  return (
    <div className="action-card">
      <span className="action-label">{done ? (action.state === "confirmed" ? "Action confirmée" : "Action annulée") : "Action en attente"}</span>
      <div className="action-summary">{action.summary}</div>
      {!done && (
        <div className="action-buttons">
          <button type="button" className="primary" disabled={action.state === "working"} onClick={() => onDecide(true)}>
            Confirmer
          </button>
          <button type="button" className="secondary-btn" disabled={action.state === "working"} onClick={() => onDecide(false)}>
            Annuler
          </button>
        </div>
      )}
      {!done && <span className="muted small-text">Expire dans 10 minutes.</span>}
    </div>
  );
}
