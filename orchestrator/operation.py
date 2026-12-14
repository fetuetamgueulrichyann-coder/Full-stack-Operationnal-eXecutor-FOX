"""Suivi des effets de bord d'UNE opération (un message traité par FOX).

Sert à décider si une opération interrompue (autorisation d'envoi manquante, arrêt du serveur) peut être reprise
depuis le début :
- aucun outil non rejouable lancé : reprise possible ;
- un outil non rejouable lancé, terminé ou non : jamais de reprise automatique (il pourrait être rejoué en double) ;
- un outil lancé qui n'a pas fini (erreur, délai, arrêt brutal) : résultat INCERTAIN, l'utilisateur doit vérifier.
Un outil est rejouable seulement s'il se déclare tel (Tool.replayable) : par défaut, il ne l'est pas.
Aucune donnée de l'opération n'est conservée ici, seulement le nom des outils.

`sink` (facultatif) : fonction appelée AVANT le lancement d'un outil non rejouable (« start ») puis à sa fin
(« done »), pour écrire l'état en base et survivre à un arrêt du serveur. Si l'écriture « start » échoue, l'outil
n'est pas lancé : on ne prend jamais le risque d'un effet qu'on n'aurait pas pu noter.
"""
import contextvars

_BOX = contextvars.ContextVar("fox_operation_effects", default=None)


class LeaseLost(BaseException):
    """Cette reprise n'est plus la propriétaire du bail (expiré, puis reprise par une autre) : elle doit s'arrêter.

    Volontairement PAS une Exception (comme CancelledError) : aucun « except Exception » du code (relance, erreur d'outil
    renvoyée au modèle) ne peut l'avaler et continuer à travailler à la place du nouveau propriétaire.
    """


def begin(sink=None, guard=None):
    """`guard` (facultatif) : fonction appelée aux points de contrôle ; elle lève LeaseLost si le bail est perdu."""
    return _BOX.set({"effects": [], "sink": sink, "guard": guard})


def ensure_active():
    """Point de contrôle : avant chaque envoi à un fournisseur et avant chaque outil non rejouable."""
    box = _BOX.get()
    if box is not None and box.get("guard") is not None:
        box["guard"]()


def end(token):
    _BOX.reset(token)


def start(tool_name):
    """Note qu'un outil non rejouable va démarrer (incertain tant que finish() n'est pas appelé)."""
    box = _BOX.get()
    if box is None:
        return None
    ensure_active()
    index = len(box["effects"])
    if box["sink"] is not None:
        box["sink"]("start", tool_name, index)  # peut lever : l'outil ne doit alors pas tourner
    box["effects"].append({"tool": tool_name, "done": False})
    return index


def finish(mark):
    box = _BOX.get()
    if box is None or mark is None or mark >= len(box["effects"]):
        return
    box["effects"][mark]["done"] = True
    if box["sink"] is not None:
        try:
            box["sink"]("done", box["effects"][mark]["tool"], mark)
        except Exception:  # noqa: BLE001 - l'outil a réussi ; au pire il reste noté « incertain », ce qui est prudent
            pass


def summary():
    """{'started': [noms], 'uncertain': [noms]} : outils non rejouables lancés, dont ceux sans fin connue."""
    effects = (_BOX.get() or {"effects": []})["effects"]
    return {"started": [e["tool"] for e in effects], "uncertain": [e["tool"] for e in effects if not e["done"]]}


def resumable():
    return not (_BOX.get() or {"effects": []})["effects"]
