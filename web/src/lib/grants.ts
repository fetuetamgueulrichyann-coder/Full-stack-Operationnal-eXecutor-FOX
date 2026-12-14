import { useCallback, useEffect, useState } from "react";
import { ApiError, api } from "../api/client";
import { describeError } from "../api/errors";
import type { DataCategory, Grant, GrantRequest, HeldItem, SendEntry } from "../api/types";

export const CATEGORY_LABELS: Record<DataCategory, string> = {
  texte_libre: "Ce que vous écrivez ou dites",
  personnel: "Agenda, tâches, rappels, mémoire",
  metier: "Clients, devis, chantiers, comptabilité",
  fichier: "Contenu des fichiers joints",
  voix: "Lecture à voix haute",
};

export const PROVIDER_LABELS: Record<string, string> = {
  gemini: "Gemini (Google)",
  groq: "Groq",
  gemini_tts: "Gemini, voix (Google)",
  elevenlabs: "ElevenLabs, voix",
};

export const categoryLabel = (c: string) => CATEGORY_LABELS[c as DataCategory] ?? c;
export const providerLabel = (p: string) => PROVIDER_LABELS[p] ?? p;

/** Extrait la demande d'autorisation d'une réponse 409 « grant_required », ou null pour toute autre erreur. */
export function grantRequestFrom(error: unknown): GrantRequest | null {
  if (!(error instanceof ApiError) || error.status !== 409 || error.code !== "grant_required") return null;
  const d = error.data;
  if (typeof d.provider !== "string" || typeof d.operation_id !== "string" || !Array.isArray(d.missing)) return null;
  return {
    provider: d.provider,
    missing: d.missing.filter((c): c is DataCategory => typeof c === "string"),
    operation_id: d.operation_id,
    chat_id: typeof d.chat_id === "number" ? d.chat_id : null,
    resumable: d.resumable === true,
    contentKept: d.content_kept === true,
    message: error.message,
  };
}

export type GrantScope = "message" | "conversation";

/**
 * Crée les autorisations demandées : une par catégorie manquante (un fichier : une par fichier joint).
 * Action explicite de la personne, jamais déclenchée par le modèle. Renvoie les catégories qu'on ne peut pas couvrir.
 */
export async function createGrants(request: GrantRequest, scope: GrantScope, fileIds: string[], chatId: number | null): Promise<DataCategory[]> {
  const uncovered: DataCategory[] = [];
  const target = scope === "message" ? { operation_id: request.operation_id } : { chat_id: chatId ?? request.chat_id };
  for (const category of request.missing) {
    if (category === "fichier") {
      if (fileIds.length === 0) {
        uncovered.push(category);
        continue;
      }
      for (const file_id of fileIds) {
        await api("/privacy/grants", { method: "POST", body: { provider: request.provider, category, scope, file_id, ...target } });
      }
      continue;
    }
    await api("/privacy/grants", { method: "POST", body: { provider: request.provider, category, scope, ...target } });
  }
  return uncovered;
}

/** Autorisations actives, opérations en attente et derniers envois (métadonnées seulement). */
export function usePrivacyActivity() {
  const [grants, setGrants] = useState<Grant[] | null>(null);
  const [held, setHeld] = useState<HeldItem[]>([]);
  const [sends, setSends] = useState<SendEntry[] | null>(null);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      const [g, s] = await Promise.all([
        api<{ grants: Grant[]; held: HeldItem[] }>("/privacy/grants"),
        api<{ sends: SendEntry[] }>("/privacy/sends?limit=20"),
      ]);
      setGrants(g.grants);
      setHeld(g.held);
      setSends(s.sends);
      setError(null);
    } catch (e) {
      setError(describeError(e));
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const revoke = useCallback(async (id: number) => {
    try {
      await api(`/privacy/grants/${id}`, { method: "DELETE", body: {} });
      await load();
    } catch (e) {
      setError(describeError(e));
    }
  }, [load]);

  const revokeAll = useCallback(async () => {
    try {
      await api("/privacy/grants/revoke-all", { method: "POST", body: {} });
      await load();
    } catch (e) {
      setError(describeError(e));
    }
  }, [load]);

  const cancelHeld = useCallback(async (operationId: string) => {
    try {
      await api(`/privacy/held/${operationId}/cancel`, { method: "POST", body: {} });
      await load();
    } catch (e) {
      setError(describeError(e));
    }
  }, [load]);

  return { grants, held, sends, error, reload: load, revoke, revokeAll, cancelHeld };
}
