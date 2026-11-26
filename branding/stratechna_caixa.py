"""Stratechna Docs (05-11-2026): entrar com a palavra-passe da caixa de correio.

Decisão DP2 do plano das pendências (docs/PLANO-PENDENCIAS-ORBIT-PRIMEIRO.md): no Docs entra-se com o EMAIL e a
palavra-passe da CAIXA, como no Orbit (orbit.entrada_unica.antes_de_entrar, R3). Quando a palavra-passe do Docs não
serve, confirma-se no IMAP do BDS (rede privada 10.0.0.4, certificado próprio StratechnaHostingBDS — o mesmo que o
SOGo e o Orbit aceitam) e, se a caixa a aceitar, grava-se no Docs: a partir daí entra-se como sempre.

Caixas de fora (26-11-2026, N7 do plano das entradas): se o domínio tem o correio num fornecedor conhecido (Zoho,
iCloud, Fastmail — pelo MX), confirma-se no IMAP desse fornecedor, com a palavra-passe de aplicação da pessoa.

Só para utilizadores que JÁ existem e estão activos (nascem no aprovisionamento, R4) — nunca cria contas.
No máximo 5 confirmações no correio por pessoa a cada 10 minutos. Desliga-se com PAPERLESS_ENTRADA_CAIXA=0.
"""
import imaplib
import logging
import os
import socket
import ssl

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db.models import Q

log = logging.getLogger("paperless.stratechna_caixa")

_IMAP = {"host": os.environ.get("PAPERLESS_ENTRADA_CAIXA_HOST", "10.0.0.4"),
         "porta": int(os.environ.get("PAPERLESS_ENTRADA_CAIXA_PORTA", "993")),
         "nome": "StratechnaHostingBDS"}
_CERT = os.path.join(os.path.dirname(__file__), "bds-mail.crt")
_FORA = ("consumer", "AnonymousUser")


# (sufixos do MX, IMAP do fornecedor) — o mesmo quadro do Orbit (orbit/interface/calendario.py::FORNECEDORES)
_FORNECEDORES = [
    (("zoho.eu",), ("imap.zoho.eu", 993)), (("zoho.com",), ("imap.zoho.com", 993)), (("zoho.in",), ("imap.zoho.in", 993)),
    (("icloud.com", "me.com"), ("imap.mail.me.com", 993)), (("messagingengine.com",), ("imap.fastmail.com", 993)),
]


def _mx(dominio: str) -> list:
    """Servidores MX pelo resolvedor do sistema, sem bibliotecas (a imagem não tem o dnspython)."""
    import random
    import struct
    servidores = []
    try:
        for l in open("/etc/resolv.conf"):
            if l.startswith("nameserver"):
                servidores.append(l.split()[1])
    except OSError:
        pass
    pid = random.randint(0, 0xFFFF)
    q = struct.pack(">HHHHHH", pid, 0x0100, 1, 0, 0, 0) + b"".join(
        bytes([len(p)]) + p.encode() for p in dominio.strip(".").split(".")) + b"\0" + struct.pack(">HH", 15, 1)

    def nome(buf, i):
        partes, saltou, fim = [], False, None
        for _ in range(64):
            n = buf[i]
            if n == 0:
                i += 1
                break
            if n & 0xC0 == 0xC0:
                if not saltou:
                    fim = i + 2
                i, saltou = ((n & 0x3F) << 8) | buf[i + 1], True
                continue
            partes.append(buf[i + 1:i + 1 + n].decode(errors="replace"))
            i += 1 + n
        return ".".join(partes).lower(), (fim if saltou else i)

    for ns in (servidores or ["127.0.0.11"])[:3]:
        try:
            s = socket.socket(socket.AF_INET6 if ":" in ns else socket.AF_INET, socket.SOCK_DGRAM)
            s.settimeout(3)
            s.sendto(q, (ns, 53))
            buf = s.recv(4096)
            s.close()
            if struct.unpack(">H", buf[:2])[0] != pid:
                continue
            qd, an = struct.unpack(">HH", buf[4:8])
            i = 12
            for _ in range(qd):
                _, i = nome(buf, i)
                i += 4
            out = []
            for _ in range(an):
                _, i = nome(buf, i)
                tipo, _c, _t, tam = struct.unpack(">HHIH", buf[i:i + 10])
                i += 10
                if tipo == 15:
                    out.append(nome(buf, i + 2)[0])
                i += tam
            return out
        except Exception:  # noqa: BLE001
            continue
    return []


def _imap_de_fora(endereco: str):
    dominio = endereco.rsplit("@", 1)[-1].lower()
    chave = f"stratechna_caixa:mx:{dominio}"
    mx = cache.get(chave)
    if mx is None:
        mx = _mx(dominio)
        cache.set(chave, mx, 86400 if mx else 600)
    for sufixos, imap in _FORNECEDORES:
        if any(h == s or h.endswith("." + s) for h in mx for s in sufixos):
            return imap
    return None


def fora_aceita(endereco: str, pwd: str) -> bool:
    imap = _imap_de_fora(endereco)
    if not imap:
        return False
    try:
        m = imaplib.IMAP4_SSL(imap[0], imap[1], ssl_context=ssl.create_default_context(), timeout=10)
    except Exception as e:  # noqa: BLE001
        log.warning("caixa de fora: IMAP indisponível (%s)", e.__class__.__name__)
        return False
    try:
        m.login(endereco, pwd)
        return True
    except imaplib.IMAP4.error:
        return False
    finally:
        try:
            m.logout()
        except Exception:  # noqa: BLE001
            pass


def caixa_aceita(endereco: str, pwd: str) -> bool:
    return _caixa_bds(endereco, pwd) or fora_aceita(endereco, pwd)


def _caixa_bds(endereco: str, pwd: str) -> bool:
    ctx = ssl.create_default_context(cafile=_CERT)

    class _Imap(imaplib.IMAP4_SSL):
        # liga ao endereço privado mas verifica o certificado pelo nome do BDS (não há DNS para ele aqui)
        def _create_socket(self, timeout):
            return self.ssl_context.wrap_socket(socket.create_connection((_IMAP["host"], _IMAP["porta"]), timeout),
                                                server_hostname=_IMAP["nome"])

    try:
        m = _Imap(_IMAP["nome"], _IMAP["porta"], ssl_context=ctx, timeout=10)
    except Exception as e:  # noqa: BLE001 — sem correio, a entrada só não usa a caixa
        log.warning("caixa: IMAP indisponível (%s)", e.__class__.__name__)
        return False
    try:
        m.login(endereco, pwd)
        return True
    except imaplib.IMAP4.error:
        return False
    finally:
        try:
            m.logout()
        except Exception:  # noqa: BLE001
            pass


class CaixaBackend:
    """Backend de autenticação do Django: o último da lista, só corre se os outros recusarem."""

    def authenticate(self, request, username=None, password=None, email=None, **kwargs):
        login = (email or username or kwargs.get("login") or "").strip().lower()
        if "@" not in login or not password or len(password) > 128:
            return None
        User = get_user_model()
        u = (User.objects.filter(Q(username__iexact=login) | Q(email__iexact=login), is_active=True)
             .exclude(username__in=_FORA).first())
        if u is None:
            return None
        chave = f"stratechna_caixa:tentativas:{u.pk}"
        n = cache.get(chave, 0)
        if n >= 5:
            return None
        cache.set(chave, n + 1, 600)
        if not caixa_aceita((u.email or login).lower(), password):
            return None
        u.set_password(password)
        u.save(update_fields=["password"])
        cache.delete(chave)
        log.info("caixa: palavra-passe do Docs gravada a partir da caixa (utilizador %s)", u.pk)
        return u

    def get_user(self, user_id):
        User = get_user_model()
        try:
            return User.objects.get(pk=user_id, is_active=True)
        except User.DoesNotExist:
            return None
