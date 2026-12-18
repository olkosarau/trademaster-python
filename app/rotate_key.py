"""Перешифровка ключей Bybit и токенов личных ботов новым KEY_ENCRYPTION_SECRET одной транзакцией.
Запуск только через rotate-key.sh при остановленных api, worker и notifications."""
import os
import re
import sys

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from . import storage


def aead(hex_key):
    if not re.fullmatch("[a-fA-F0-9]{64}", hex_key or ""):
        raise SystemExit("Нужен ключ из 64 шестнадцатеричных символов")
    return AESGCM(bytes.fromhex(hex_key))


def reseal(old, new, nonce, cipher, context):
    """Расшифровывает старым ключом (с проверкой подлинности) и шифрует новым с новым nonce."""
    plain = old.decrypt(bytes(nonce), bytes(cipher), context.encode())
    fresh = os.urandom(12)
    return fresh, new.encrypt(fresh, plain, context.encode())


def rotate(conn, old, new):
    keys = conn.execute("""SELECT id,user_id,env,key_nonce,key_enc,secret_nonce,secret_enc
        FROM api_keys FOR UPDATE""").fetchall()
    for kid, uid, env, kn, ke, sn, se in keys:
        prefix = f"{uid}:{env}:{kid}:"
        kn2, ke2 = reseal(old, new, kn, ke, prefix + "key")
        sn2, se2 = reseal(old, new, sn, se, prefix + "secret")
        conn.execute("""UPDATE api_keys SET key_nonce=%s,key_enc=%s,secret_nonce=%s,secret_enc=%s,
            enc_key_version=enc_key_version+1 WHERE id=%s""", (kn2, ke2, sn2, se2, kid))
    bots = conn.execute("SELECT user_id,bot_id,nonce,token_enc FROM personal_bots FOR UPDATE").fetchall()
    for uid, bid, nonce, cipher in bots:
        n2, c2 = reseal(old, new, nonce, cipher, f"{uid}:bot:{bid}")
        conn.execute("UPDATE personal_bots SET nonce=%s,token_enc=%s WHERE user_id=%s AND bot_id=%s",
                     (n2, c2, uid, bid))
    llm = conn.execute("SELECT user_id,provider,nonce,key_enc FROM llm_keys FOR UPDATE").fetchall()
    for uid, provider, nonce, cipher in llm:
        n2, c2 = reseal(old, new, nonce, cipher, f"{uid}:llm:{provider}")
        conn.execute("UPDATE llm_keys SET nonce=%s,key_enc=%s WHERE user_id=%s", (n2, c2, uid))
    return len(keys), len(bots) + len(llm)


def main():
    old = aead(os.environ.get("KEY_ENCRYPTION_SECRET"))
    new_hex = os.environ.get("NEW_KEY_ENCRYPTION_SECRET", "")
    if new_hex.lower() == os.environ.get("KEY_ENCRYPTION_SECRET", "").lower():
        raise SystemExit("Новый ключ совпадает со старым")
    new = aead(new_hex)
    with storage.connect() as conn:  # при любой ошибке транзакция откатывается целиком
        conn.execute("SELECT pg_advisory_xact_lock(839222)")
        keys, bots = rotate(conn, old, new)
    print(f"Перешифровано ключей Bybit: {keys}, токенов ботов и ИИ-ключей: {bots}")


if __name__ == "__main__":
    sys.exit(main())
