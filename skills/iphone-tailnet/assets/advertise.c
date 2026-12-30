// advertise.c: register a Bonjour service for another host, on one interface only.
// Like `dns-sd -P`, which registers on every interface; remotepairingd then
// connects through whichever interface it heard the record on, so the record
// has to be heard only on the interface whose address the relays listen on.
//
//   advertise <ifname> <instance> <type> <port> <host> <ipv4> [key=value ...]
#include <arpa/inet.h>
#include <dns_sd.h>
#include <net/if.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static void reg_cb(DNSServiceRef s, DNSServiceFlags f, DNSServiceErrorType e, const char *n, const char *t,
                   const char *d, void *c) {
    (void)s; (void)f; (void)c;
    if (e) fprintf(stderr, "register failed: %d\n", e);
    else fprintf(stderr, "registered %s.%s%s\n", n, t, d);
}
static void rec_cb(DNSServiceRef s, DNSRecordRef r, DNSServiceFlags f, DNSServiceErrorType e, void *c) {
    (void)s; (void)r; (void)f; (void)c;
    if (e) fprintf(stderr, "address record failed: %d\n", e);
}

int main(int argc, char **argv) {
    if (argc < 7) { fprintf(stderr, "usage: advertise ifname instance type port host ipv4 [k=v ...]\n"); return 2; }
    uint32_t ifi = if_nametoindex(argv[1]);
    if (!ifi) { fprintf(stderr, "no interface %s\n", argv[1]); return 1; }
    struct in_addr a;
    if (inet_pton(AF_INET, argv[6], &a) != 1) { fprintf(stderr, "bad address\n"); return 1; }

    TXTRecordRef txt; TXTRecordCreate(&txt, 0, NULL);
    for (int i = 7; i < argc; i++) {
        char *eq = strchr(argv[i], '=');
        if (!eq) continue;
        *eq = 0;
        TXTRecordSetValue(&txt, argv[i], (uint8_t)strlen(eq + 1), eq + 1);
    }

    DNSServiceRef conn, svc;
    DNSRecordRef rec;
    if (DNSServiceCreateConnection(&conn)) return 1;
    if (DNSServiceRegisterRecord(conn, &rec, kDNSServiceFlagsUnique, ifi, argv[5], kDNSServiceType_A,
                                 kDNSServiceClass_IN, 4, &a, 240, rec_cb, NULL)) { fprintf(stderr, "A record\n"); return 1; }
    svc = conn;
    if (DNSServiceRegister(&svc, kDNSServiceFlagsShareConnection, ifi, argv[2], argv[3], "local", argv[5],
                           htons((uint16_t)atoi(argv[4])), TXTRecordGetLength(&txt), TXTRecordGetBytesPtr(&txt),
                           reg_cb, NULL)) { fprintf(stderr, "register\n"); return 1; }
    for (;;) if (DNSServiceProcessResult(conn)) return 1;
}
