/* wxkeyhook.c: Interpose CCKeyDerivationPBKDF inside a temporary WeChat copy.
 * Writes directly to the file specified by LIWECHAT_HOOK_LOG (falling back to
 * STDERR_FILENO) so logs survive even if WeChat closes/redirects stdio.
 */
#include <CommonCrypto/CommonKeyDerivation.h>
#include <fcntl.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

static void write_hook_log(const char *msg) {
    size_t len = strlen(msg);
    const char *path = getenv("LIWECHAT_HOOK_LOG");
    if (path && path[0] != '\0') {
        int fd = open(path, O_WRONLY | O_CREAT | O_APPEND, 0600);
        if (fd >= 0) {
            (void)write(fd, msg, len);
            close(fd);
            return;
        }
    }
    (void)write(STDERR_FILENO, msg, len);
}

static void hex_encode(char *out, const unsigned char *buf, size_t len) {
    static const char digits[] = "0123456789abcdef";
    for (size_t i = 0; i < len; i++) {
        out[2 * i] = digits[buf[i] >> 4];
        out[2 * i + 1] = digits[buf[i] & 0x0f];
    }
    out[2 * len] = '\0';
}

int liwechat_pbkdf(CCPBKDFAlgorithm algorithm,
                   const char *password, size_t passwordLen,
                   const uint8_t *salt, size_t saltLen,
                   CCPseudoRandomAlgorithm prf, unsigned rounds,
                   uint8_t *derivedKey, size_t derivedKeyLen);

static const struct {
    const void *replacement;
    const void *replacee;
} interposers[] __attribute__((section("__DATA,__interpose"))) __attribute__((used)) = {
    { (const void *)liwechat_pbkdf, (const void *)CCKeyDerivationPBKDF },
};

int liwechat_pbkdf(CCPBKDFAlgorithm algorithm,
                   const char *password, size_t passwordLen,
                   const uint8_t *salt, size_t saltLen,
                   CCPseudoRandomAlgorithm prf, unsigned rounds,
                   uint8_t *derivedKey, size_t derivedKeyLen) {
    typedef int (*pbkdf_fn_t)(CCPBKDFAlgorithm, const char *, size_t,
                              const uint8_t *, size_t, CCPseudoRandomAlgorithm,
                              unsigned, uint8_t *, size_t);
    pbkdf_fn_t real_fn = (pbkdf_fn_t)interposers[0].replacee;
    int rc = real_fn(algorithm, password, passwordLen, salt, saltLen, prf,
                     rounds, derivedKey, derivedKeyLen);

    if (rounds >= 64000 || (passwordLen == 32 && saltLen == 16)) {
        size_t n_pw = passwordLen < 128 ? passwordLen : 128;
        size_t n_salt = saltLen < 64 ? saltLen : 64;
        size_t n_dk = derivedKeyLen < 128 ? derivedKeyLen : 128;
        char h_pw[260], h_salt[132], h_dk[260];
        if (password && n_pw > 0) {
            hex_encode(h_pw, (const unsigned char *)password, n_pw);
        } else {
            h_pw[0] = '\0';
        }
        if (salt && n_salt > 0) {
            hex_encode(h_salt, salt, n_salt);
        } else {
            h_salt[0] = '\0';
        }
        if (derivedKey && n_dk > 0) {
            hex_encode(h_dk, derivedKey, n_dk);
        } else {
            h_dk[0] = '\0';
        }
        char line[1024];
        snprintf(line, sizeof(line),
                 "LIWECHAT_PBKDF2 rounds=%u pwlen=%zu saltlen=%zu pw=%s salt=%s dk=%s\n",
                 rounds, passwordLen, saltLen, h_pw, h_salt, h_dk);
        write_hook_log(line);
    }
    return rc;
}

__attribute__((constructor))
static void liwechat_hook_init(void) {
    char line[128];
    snprintf(line, sizeof(line), "LIWECHAT_HOOK_LOADED pid=%d\n", (int)getpid());
    write_hook_log(line);
}
