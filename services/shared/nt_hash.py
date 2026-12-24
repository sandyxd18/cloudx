"""The hash of a password that SMB uses: MD4 (RFC 1320) of its UTF-16. hashlib has no MD4 where OpenSSL 3 keeps it away.
It is no protection of a weak password, and whoever has it can sign in with it: it is stored for passwords that are made at random."""
import struct

ROUNDS = (
    (0x00000000, (3, 7, 11, 19), tuple(range(16)), lambda x, y, z: (x & y) | (~x & z)),
    (0x5A827999, (3, 5, 9, 13), (0, 4, 8, 12, 1, 5, 9, 13, 2, 6, 10, 14, 3, 7, 11, 15), lambda x, y, z: (x & y) | (x & z) | (y & z)),
    (0x6ED9EBA1, (3, 9, 11, 15), (0, 8, 4, 12, 2, 10, 6, 14, 1, 9, 5, 13, 3, 11, 7, 15), lambda x, y, z: x ^ y ^ z),
)


def nt_hash(password: str) -> str:
    text = password.encode("utf-16-le")
    data = text + b"\x80" + b"\0" * ((55 - len(text)) % 64) + struct.pack("<Q", 8 * len(text))
    state = (0x67452301, 0xEFCDAB89, 0x98BADCFE, 0x10325476)
    for at in range(0, len(data), 64):
        words, (a, b, c, d) = struct.unpack("<16I", data[at:at + 64]), state
        for add, shifts, order, f in ROUNDS:
            for i, k in enumerate(order):
                x, s = (a + f(b, c, d) + words[k] + add) & 0xFFFFFFFF, shifts[i % 4]
                a, b, c, d = d, ((x << s) | (x >> (32 - s))) & 0xFFFFFFFF, b, c
        state = tuple((old + new) & 0xFFFFFFFF for old, new in zip(state, (a, b, c, d)))
    return struct.pack("<4I", *state).hex().upper()
