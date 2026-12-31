# How a phone proves who it is to the router

The design behind epic [#167](https://github.com/quadseven/zippie/issues/167) on one page: each phone holds its own certificate
instead of one token shared by all. It says what is decided, what is built and
what is open. How to set it up is in
[architecture.md](architecture.md#router-console-device-authorization).

## Why

The console's write token is one secret for every device. Whoever sees it once
can use it for ever, a lost phone cannot be cut off without cutting off all of
them, and the router cannot tell which phone made a change.

## The design

1. **The phone makes its own key** (ECDSA P-256) and never sends it anywhere.
2. **Home issues the certificate**, after the operator approved that phone. The
   router holds the home CA's public certificate and never its key.
3. **The router keeps a list of phones**, by certificate fingerprint, each
   `active` or `revoked`. It reads the list again on every write.
4. **A write over HTTPS presents the certificate.** That is the identity: the
   router logs `by=device:<id>`, whatever the leg is called or its address is.
5. **Reading needs no certificate.** The status page has to answer when
   everything else is broken. So everybody on the router's Wi-Fi can read a
   phone's `device_id` there: name the device in the list, never its owner.

## Decisions

| Question | Answer | Where |
|---|---|---|
| May the travel router issue certificates? | No. A stolen router could enroll phones that stay trusted after the theft. | [#159](https://github.com/quadseven/zippie/issues/159), D36 in [DECISIONS.md](../DECISIONS.md) |
| What must work with no way home? | Everything a phone does that already has its certificate. Enrolling a new phone may need the internet once. | [#160](https://github.com/quadseven/zippie/issues/160) |
| Is another project's pairing reused? | The question is closed: it was about a credential that is not a certificate, and this one is. | [#161](https://github.com/quadseven/zippie/issues/161) |
| How does a revocation reach a router that is offline? | By the end of the certificate: one that is not renewed stops working. On the router itself, the entry in its list can be set to `revoked` at once. Worst case without that: the rest of the certificate's life. `revoked` stops the certificate only: a lost phone that also knows the shared token is cut off when that token is changed too. | [#162](https://github.com/quadseven/zippie/issues/162) |
| How do we leave the shared token without a lockout? | Both are accepted until every phone in the list is `migrated`. Then the token is refused, and a switch on the router can accept it again, for one hour by default and a day at most. The old token still works that switch, so the last step of the migration is to change the token. | [#163](https://github.com/quadseven/zippie/issues/163), [#344](https://github.com/quadseven/zippie/issues/344) |
| Does the router need an extra crypto package to check signatures? | No. Python's own `ssl` checks the certificate, so there is nothing to vendor. | [#164](https://github.com/quadseven/zippie/issues/164) |

## When a certificate ends while the router is offline

A phone is to renew at a third of its certificate's life, so an ordinary trip
never reaches the end. If it does reach it:

- The router refuses the certificate in the TLS handshake. The phone can no
  longer announce its leg or change anything with it.
- Its leg is not renewed and lapses. The other phones are not affected.
- The status page still answers, without a certificate.
- The router does not extend it and does not make an exception. The phone
  enrolls again with a new PIN as soon as it can reach home; that needs the PIN
  but not physical access ([#160](https://github.com/quadseven/zippie/issues/160), [#175](https://github.com/quadseven/zippie/issues/175)).
- If the bond needs that phone before then, the operator can switch the shared
  token back on at the router, for an hour by default ([#344](https://github.com/quadseven/zippie/issues/344)).

The router judges the date by its own clock, so a router that starts with a wrong
clock can refuse a good certificate until it has the time.

## What is built

| Part | State |
|---|---|
| HTTPS on the router's console, beside HTTP | built and tested |
| Certificate check, list of phones, revocation of a certificate, `by=device:<id>` in the log | built and tested ([#352](https://github.com/quadseven/zippie/issues/352)) |
| Switch back to the shared token | built and tested; not yet proven in the field ([#344](https://github.com/quadseven/zippie/issues/344)) |
| Android's network rules name no address | done |
| Issuing at home after approval, and renewal | not built; by hand with `openssl` today |
| The iPhone and Android apps present a certificate | not built; both still use the shared token |
| Pairing the iPhone by QR code | not built |
| The leg's row in the status names the phone that announced it, as `announced_by_device` | built and tested; absent for a leg announced with the shared token |

## Open question

As built, one certificate covers every write: announce, withdraw, and later
changes to any leg. Whether that stays or a phone should only change its own leg
is **not decided**. It matters once a phone that is not the household's own gets
a certificate.
