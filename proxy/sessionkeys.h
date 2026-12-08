/* Reading the login session keys out of the game connection's handshake.
 *
 * Separated from dllmain.c because these two functions are pure -- bytes in, fields out, no
 * sockets, no Windows, no globals -- which means they can be tested on the desk instead of by
 * launching a game client and reading a log. See test-sessionkeys.c, which builds the packet
 * from the Java definitions and checks these recover it.
 *
 * Every rule below comes from Java in this repository, not from watching the wire:
 *
 *     framing   files/src/l2jchill/mmocore/SelectorThread.java:395
 *     cipher    files/src/l2jchill/game/network/GameCrypt.java:21-46
 *     key tail  files/src/l2jchill/BlowFishKeygen.java:40-47
 *     packet    files/src/l2jchill/game/network/clientpackets/AuthLogin.java:46-51
 *
 * Where this disagrees with those files, those files are right.
 */
#ifndef SESSIONKEYS_H
#define SESSIONKEYS_H

#include <string.h>

#define L2_ACCOUNT_MAX 48

/* KeyPacket carries only the low 8 bytes; the high 8 are a compile-time constant on both
 * sides. Get this wrong and everything from byte 8 of the first packet decrypts to noise. */
static const unsigned char L2_KEY_TAIL[8] = { 0xC8, 0x27, 0x93, 0x01, 0xA1, 0x6C, 0x31, 0x97 };

struct l2_session_keys {
    char account[L2_ACCOUNT_MAX];
    int play_key1, play_key2, login_key1, login_key2;
};

/* GameCrypt.java:21-46, transcribed. A rolling XOR with one byte of feedback; the "blowfish"
 * flag in KeyPacket is a flag the client ignores at this stage, not a description.
 *
 * The counter that advances key[8..11] by the packet size is deliberately absent: this only
 * ever decrypts AuthLogin, the FIRST encrypted packet on the connection, so the key is still
 * in its initial state. Decrypt one packet and stop. */
static void l2_game_decrypt(unsigned char *raw, int size, const unsigned char *key)
{
    int i;
    unsigned char temp = 0;

    for (i = 0; i < size; i++) {
        const unsigned char temp2 = raw[i];
        raw[i] = (unsigned char)(temp2 ^ key[i & 15] ^ temp);
        temp = temp2;
    }
}

/* The inverse of the above, which is what the CLIENT does on the way out. GameCrypt.java:48-67.
 *
 * The two differ in one place and it is easy to miss: decrypt feeds back the byte it READ,
 * encrypt feeds back the byte it WROTE. That is what makes them inverses rather than the same
 * function twice, and getting it backwards produces output that decrypts cleanly for exactly
 * one byte.
 *
 * Needed for the outbound bridge: to put a packet of our own onto the wire it has to be
 * encrypted with the key the server expects next, and to leave the stream in step every
 * following packet has to be re-encrypted too. */
static void l2_game_encrypt(unsigned char *raw, int size, const unsigned char *key)
{
    int i;
    unsigned char temp = 0;

    for (i = 0; i < size; i++) {
        const unsigned char temp2 = (unsigned char)(raw[i] ^ key[i & 15] ^ temp);
        raw[i] = temp2;
        temp = temp2;
    }
}

/* Advance a key the way GameCrypt does after every packet, per direction:
 *
 *     old  = key[8..11] as a little-endian int32
 *     old += size                                    <- the BODY size, not the framed size
 *     key[8..11] = old
 *
 * GameCrypt.java:35-45 (decrypt) and 57-67 (encrypt), which are the same arithmetic on
 * different keys. This is the whole reason reading one packet is easy and reading the stream
 * is not: miss a packet, or count its size wrong, and every packet after it decrypts to noise
 * with nothing to say what went wrong. */
static void l2_game_advance(unsigned char *key, int size)
{
    unsigned int old = (unsigned int)key[8] |
                       ((unsigned int)key[9] << 8) |
                       ((unsigned int)key[10] << 16) |
                       ((unsigned int)key[11] << 24);
    old += (unsigned int)size;
    key[8]  = (unsigned char)(old & 0xFF);
    key[9]  = (unsigned char)((old >> 8) & 0xFF);
    key[10] = (unsigned char)((old >> 16) & 0xFF);
    key[11] = (unsigned char)((old >> 24) & 0xFF);
}

static int l2_read_i32(const unsigned char *p)
{
    return (int)((unsigned int)p[0] | ((unsigned int)p[1] << 8) |
                 ((unsigned int)p[2] << 16) | ((unsigned int)p[3] << 24));
}

/* A decrypted AuthLogin body. Returns 1 and fills `out` only if every field is present and
 * plausible; a partial or unexpected packet is rejected rather than guessed at, because the
 * result is used to claim an identity.
 *
 *     1  byte    0x08
 *     S  string  account name, UTF-16LE, NUL-terminated
 *     D  int32   playKey2      <- 2 BEFORE 1; the inversion is real, and is in the source
 *     D  int32   playKey1
 *     D  int32   loginKey1
 *     D  int32   loginKey2
 */
static int l2_parse_authlogin(const unsigned char *body, int len, struct l2_session_keys *out)
{
    int i, name_bytes = -1, keys_at, n = 0;

    if (len < 1 || body[0] != 0x08 || !out)
        return 0;

    /* The terminator must be found on the string's own two-byte grid. Scanning for a single
     * zero byte would stop inside any character whose high byte is zero -- which is every
     * ASCII character there is. */
    for (i = 1; i + 1 < len; i += 2) {
        if (body[i] == 0x00 && body[i + 1] == 0x00) {
            name_bytes = i - 1;
            break;
        }
    }
    if (name_bytes < 0)
        return 0;

    /* Account names are ASCII. Narrowing by hand beats a conversion that would have to be told
     * what to do with a character that cannot legitimately occur here. */
    for (i = 1; i + 1 <= name_bytes && n < L2_ACCOUNT_MAX - 1; i += 2) {
        const unsigned char lo = body[i], hi = body[i + 1];
        if (hi != 0x00 || lo < 0x20 || lo > 0x7E)
            return 0;
        out->account[n++] = (char)lo;
    }
    out->account[n] = '\0';
    if (n == 0)
        return 0;

    keys_at = 1 + name_bytes + 2;      /* name, then its two terminator bytes */
    if (keys_at + 16 > len)
        return 0;

    out->play_key2  = l2_read_i32(body + keys_at);
    out->play_key1  = l2_read_i32(body + keys_at + 4);
    out->login_key1 = l2_read_i32(body + keys_at + 8);
    out->login_key2 = l2_read_i32(body + keys_at + 12);
    return 1;
}

#endif /* SESSIONKEYS_H */
