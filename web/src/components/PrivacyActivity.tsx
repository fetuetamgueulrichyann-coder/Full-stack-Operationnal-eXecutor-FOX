import { useState } from "react";
import type { Grant } from "../api/types";
import { categoryLabel, providerLabel, usePrivacyActivity } from "../lib/grants";

function when(iso: string): string {
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? "" : d.toLocaleString("fr-FR", { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
}

function scopeText(g: Grant): string {
  return g.scope === "message" ? "Ce message seulement" : "Toute la conversation";
}

const KIND_TEXT = { message: "Message", mail: "Courrier", voice: "Lecture à voix haute" } as const;

/** Autorisations actives (retirables), opérations en attente et derniers envois : métadonnées seulement, jamais le contenu. */
export function PrivacyActivity() {
  const { grants, held, sends, error, revoke, revokeAll, cancelHeld } = usePrivacyActivity();
  const [confirming, setConfirming] = useState(false);

  return (
    <>
      {error && <div className="banner error" role="alert">{error}</div>}

      <section className="pv-section" aria-label="Autorisations actives">
        <div className="row-between">
          <h2>Autorisations actives</h2>
          {confirming ? (
            <span className="form-actions">
              <button type="button" className="secondary compact danger" onClick={() => { setConfirming(false); void revokeAll(); }}>Oui, tout retirer</button>
              <button type="button" className="secondary compact" onClick={() => setConfirming(false)}>Annuler</button>
            </span>
          ) : (
            <button type="button" className="secondary compact danger" disabled={!grants?.length} onClick={() => setConfirming(true)}>Tout retirer</button>
          )}
        </div>
        <p className="sub">Ce que vous avez permis d'envoyer, et jusqu'à quand. Retirer une autorisation s'applique tout de suite.</p>
        {grants && grants.length === 0 && <p className="muted small-text">Aucune autorisation active.</p>}
        <div>
          {grants?.map((g) => (
            <div key={g.id} className="list-item">
              <span className="grow-text">
                <strong>{categoryLabel(g.category)}</strong> → {providerLabel(g.provider)}
                <span className="muted small-text"> · {scopeText(g)} · jusqu'à {when(g.expires_at)}</span>
              </span>
              <button type="button" className="secondary compact" aria-label={`Retirer l'autorisation : ${categoryLabel(g.category)} pour ${providerLabel(g.provider)}`} onClick={() => void revoke(g.id)}>Retirer</button>
            </div>
          ))}
        </div>
        {held.length > 0 && (
          <div>
            <h3 className="pv-subtitle">En attente de votre autorisation</h3>
            {held.map((h) => (
              <div key={h.operation_id} className="list-item">
                <span className="grow-text">
                  {KIND_TEXT[h.kind] ?? "Demande"} → {providerLabel(h.provider)}
                  <span className="muted small-text"> · {h.missing.map(categoryLabel).join(", ")} · expire à {when(h.expires_at)}</span>
                </span>
                <button type="button" className="secondary compact" aria-label="Annuler cette demande" onClick={() => void cancelHeld(h.operation_id)}>Annuler</button>
              </div>
            ))}
          </div>
        )}
      </section>

      <section className="pv-section" aria-label="Derniers envois">
        <h2>Derniers envois</h2>
        <p className="sub">Chaque envoi à un fournisseur extérieur : qui, quelles catégories, quand. Jamais le contenu.</p>
        {sends && sends.length === 0 && <p className="muted small-text">Aucun envoi pour l'instant.</p>}
        <div>
          {sends?.map((s, i) => (
            <div key={`${s.at}-${i}`} className="list-item">
              <span className="grow-text">
                <strong>{providerLabel(s.provider)}</strong> · {s.categories.length ? s.categories.map(categoryLabel).join(", ") : "aucune donnée"}
                <span className="muted small-text"> · {s.outcome_label}</span>
              </span>
              <span className="muted small-text">{when(s.at)}</span>
            </div>
          ))}
        </div>
      </section>
    </>
  );
}
