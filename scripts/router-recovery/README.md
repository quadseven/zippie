# Enrolled router recovery

This opt-in bootstrap targets the vendor image with the standalone Python runtime, OpenSSL CLI, a working clock, trusted CAs and a previously enrolled router. It does not enroll a new device. A factory reset or upgrade that discards settings is outside its scope.

## Prepare

1. On a trusted builder use a clean, reviewed checkout and run `python3 scripts/router-recovery/release.py --prepare STAGE` with a new staging directory. The ZIP contains code, the procd service and selected helpers. Review its SHA-256 in private infrastructure and pin it there. Muster supplies the archive, including when the local copy disappears. A release change requires a new reviewed digest in the base declaration.
2. On the policy host use `python3 scripts/router-recovery/declare.py RELEASE_SHA CONFIG DEVICE_POLICY PATHS ARCHIVE`. CONFIG is the approved rendered packet-mode TOML. PATHS is the protected client paths JSON object keyed by configured leg name, with a private key and matching inside address per provisioned path. ARCHIVE is the reviewed release ZIP. DEVICE_POLICY is the existing device-scoped app-config inside the protected policy workspace. Use an exclusive writer and the normal policy publication process. The renderer adds a release digest, an enabled service, base64 TOML, client paths and release bytes. Base64 offers no confidentiality. Keep this file out of source control and logs. Maintain the existing datapath subject in that same protected device policy.
3. Install the staged boot directory and init service through private base provisioning. Put the trusted HTTPS Muster origin in /etc/zippie-boot/base. Merge the preservation list with /etc/sysupgrade.conf. Preserve the existing enrollment in /etc/zippie/muster. Do not archive settings outside the device. Enable the recovery unit and verify the upgrade inventory before an upgrade.

## Verify

Run `sysupgrade -l` into a root-only temporary file on the device. Run `sh /etc/zippie-boot/inventory.sh / LIST` against its absolute path. Remove the temporary list. A missing file, absent interpreter link or missing boot symlink fails the check. Inventory membership alone cannot establish available flash space or vendor restore behavior. Validate the actual firmware and preservation budget before flashing.

At boot the recovery service requests device configuration using a signed nonce. It checks the returned archive against both pins, validates the config with that build, repairs individual files atomically and checks both process replacement and the serving fingerprint. For a running installation the installer links prior files locally and rolls back failed starts. This handles caught failures. It cannot guarantee rollback on abrupt power loss. A separate signed report carries a bounded outcome and release identifier. Failures retry after 90 seconds. An existing safe-mode marker prevents repair. The process exits after an accepted healthy report. This is boot repair, not continuous deployment.

## Field acceptance

Wait for recovery clearance. Establish independent management access and a rollback path. Preserve enrollment, bootstrap, interpreter, safe-mode controls, pairing state and uplink settings. Remove only the approved replaceable files in a controlled rehearsal. Reboot once and observe without intervening. Require a new accepted report, an answering router, at least one carrying leg and phone telemetry. Record failures without credentials. Do not declare success from inventory or local status alone.

## Automatic leg re-pairing

Use the persistent agent state directory `/etc/zippie/state` in device policy. A settings-preserving upgrade retains the console write credential, stable per-device discovery records, leg overrides and usage counters. The preflight checks every existing file in this group. The upgrade check refuses blank credentials, an unreadable or empty device store, or a paired store without its write credential. Keep this directory and the Muster identity outside any deliberate agent and config removal.

Returning companions renew their leases with their existing enrollment. No new approval, code or address pin is needed. A disconnected phone stays absent until its next authenticated announcement. A new device still needs approval. Losing the retained enrollment itself requires provisioning again. Never grant access based on a matching name or a previous IP address.

Before a field rehearsal record each enrolled leg by its stable identifier, without tokens or discovery material. Compare every returning identity and fresh lease, including standby legs, to that baseline. Confirm that the hub shows the router answering and that at least one leg carries traffic. A single carrying leg cannot demonstrate that every companion returned.
