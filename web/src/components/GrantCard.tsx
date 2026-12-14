import { useState } from "react";
import { api } from "../api/client";
import { describeError } from "../api/errors";
import type { GrantRequest } from "../api/types";
import { categoryLabel, createGrants, providerLabel } from "../lib/grants";
import { Icon } from "./Icon";

interface Props {
  request: GrantRequest;
  /** Fichiers joints à ce message (nécessaires pour autoriser la catégorie « fichier »). */
  fileIds?: string[];
  /** Conversation en cours : permet d'autoriser « pour cette conversation » (jamais en mode privé). */
  chatId: number | null;
  /** Message : l'autorisation est donnée, on reprend (ou on renvoie) la demande. Voix : on invite à réécouter. */
  kind: "message" | "voice";
  /** Appelé une fois les autorisations créées. */
  onAuthorized: (request: GrantRequest) => void | Promise<void>;
  /** Appelé après « Annuler » (le message retenu est supprimé côté serveur). */
  onCancelled: () => void;
}

/**
 * Demande d'autorisation avant d'envoyer des données à un fournisseur extérieur.
 * Trois choix explicites : ce message seulement, toute la conversation (12 h au plus), ou annuler. Rien ne part avant.
 */
export function GrantCard({ request, fileIds = [], chatId, kind, onAuthorized, onCancelled }: Props) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const provider = providerLabel(request.provider);
  const conversation = request.chat_id ?? chatId;
  const needsFile = request.missing.includes("fichier");
  const fileBlocked = needsFile && fileIds.length === 0;

  async function authorize(scope: "message" | "conversation") {
    setBusy(true);
    setError(null);
    try {
      const uncovered = await createGrants(request, scope, fileIds, chatId);
      if (uncovered.length > 0) {
        setError("Le contenu des fichiers ne peut être autorisé qu'avec les fichiers joints au message : renvoyez-le avec ses fichiers.");
        return;
      }
      await onAuthorized(request);
    } catch (e) {
      setError(describeError(e));
    } finally {
      setBusy(false);
    }
  }

  async function cancel() {
    setBusy(true);
    try {
      if (request.resumable || kind === "voice") await api(`/privacy/held/${request.operation_id}/cancel`, { method: "POST", body: {} });
    } catch {
      // déjà expiré ou annulé : rien à faire de plus
    } finally {
      setBusy(false);
      onCancelled();
    }
  }

  // Un message : « ce message » reprend l'opération. Une lecture à voix haute : seule la conversation permet de réécouter.
  const canMessage = kind === "message" && !fileBlocked;
  const canConversation = conversation !== null && !needsFile;

  return (
    <section className="grant-card" role="alertdialog" aria-labelledby="grant-title" aria-describedby="grant-body">
      <div className="grant-head">
        <Icon name="privacy" size={20} />
        <h3 id="grant-title">Votre autorisation est nécessaire</h3>
      </div>
      <div id="grant-body" className="grant-body">
        <p>
          {kind === "voice" ? "Pour lire cette réponse à voix haute" : "Pour répondre"}, FOX doit envoyer des données à <strong>{provider}</strong>. Rien n'a été envoyé.
        </p>
        <ul className="grant-list">
          {request.missing.map((c) => <li key={c}>{categoryLabel(c)}</li>)}
        </ul>
        {request.resumable && !request.contentKept && (
          <p className="muted small-text">Mode privé : FOX n'a rien gardé de votre message, il sera renvoyé depuis cette page.</p>
        )}
        {fileBlocked && <p className="muted small-text">Les fichiers joints ne peuvent pas être autorisés ici : renvoyez le message avec ses fichiers.</p>}
      </div>
      {error && <div className="banner error" role="alert">{error}</div>}
      <div className="form-actions">
        {canMessage && <button type="button" className="compact" disabled={busy} onClick={() => void authorize("message")}>Autoriser ce message</button>}
        {canConversation && (
          <button type="button" className={canMessage ? "secondary compact" : "compact"} disabled={busy} onClick={() => void authorize("conversation")}>
            {kind === "voice" ? "Autoriser la lecture dans cette conversation" : "Autoriser pour cette conversation"}
          </button>
        )}
        <button type="button" className="secondary compact" disabled={busy} onClick={() => void cancel()}>Annuler</button>
      </div>
      <p className="hint">Vous pouvez retirer une autorisation à tout moment dans Confidentialité. Une autorisation de conversation dure 12 heures au plus.</p>
    </section>
  );
}
