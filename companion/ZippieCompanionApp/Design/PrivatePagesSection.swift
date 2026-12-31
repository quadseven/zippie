import SwiftUI
import UIKit
import VisionKit
import ZippieCompanionKit

/// Private pages while the Tailscale app is off: one setup code in, one key code
/// out, one switch. What the phone may open is decided at home.
struct PrivatePagesSection: View {
    /// The running tunnel keeps the settings it was started with.
    let locked: Bool

    /// The screen asks only while the app is in front (#911).
    @Environment(\.scenePhase) private var scenePhase

    @State private var access = Settings.privateAccess
    @State private var isOn = Settings.privateAccessOn
    @State private var keyCode: String?
    @State private var entry = ""
    @State private var problem: String?
    @State private var scanning = false
    @State private var status: PrivateAccessStatus?

    var body: some View {
        VStack(alignment: .leading, spacing: Space.snug) {
            SectionHead(title: "Private pages",
                        note: "Opens your private pages through Zippie while the Tailscale app is off. "
                            + "Everything else on this phone goes its usual way.")
            Group {
                if DataScannerViewController.isSupported {
                    ActionButton(title: "Scan private pages code", role: .quiet) { scanning = true }
                }
                FieldRow(label: "Setup code", text: $entry)
                if !entry.isEmpty {
                    ActionButton(title: "Use this setup code", role: .quiet) { use(entry) }
                }
                if access != nil {
                    Toggle("Open private pages", isOn: $isOn)
                        .font(Kind.body())
                        .onChange(of: isOn) { Settings.privateAccessOn = $0 }
                    Note(text: "Away from the router, press Start by hand, and start again when you are back. "
                       + "Zippie switches the Tailscale app off while it runs.")
                }
            }
            .disabled(locked)
            .opacity(locked ? 0.5 : 1)
            if locked { Note(text: "Stop the relay to change this.") }

            if let keyCode {
                Note(text: "This phone's key code. It is not a secret. Send it to whoever gave you the setup code.")
                Text(keyCode)
                    .font(.footnote.monospaced())
                    .foregroundStyle(Ink.secondary)
                    .textSelection(.enabled)
                ActionButton(title: "Copy key code", role: .quiet) {
                    UIPasteboard.general.string = keyCode
                }
            }
            if let status { Note(text: status.sentence, tone: status == .connected || status == .keyWorks ? .plain : .warning) }
            if let problem { Note(text: problem, tone: .warning) }
        }
        .sheet(isPresented: $scanning) {
            ConsoleSetupScanner(onPayload: use, onFailure: { message in
                scanning = false
                problem = message
            })
        }
        .onAppear { if access != nil { showKey() } }
        .task(id: scenePhase) {
            guard scenePhase == .active else { return }
            while !Task.isCancelled {
                status = PrivateAccessStatus.read(from: Settings.store)
                try? await Task.sleep(nanoseconds: 2_000_000_000)
            }
        }
    }

    private func use(_ code: String) {
        scanning = false
        guard let read = PrivateAccess(code: code) else {
            problem = "This is not a private pages code. Nothing has changed."
            return
        }
        problem = nil
        entry = ""
        access = read
        Settings.privateAccess = read
        showKey(healing: true)
    }

    /// Makes the phone's key the first time, and after a scan the only place a
    /// damaged one is remade: merely opening this page shows the key or the
    /// message, it never throws an old key away.
    private func showKey(healing: Bool = false) {
        do {
            keyCode = try healing ? PhoneKey.loadOrHeal().publicCode
                                  : PhoneKey.loadOrCreate().publicCode
        } catch {
            keyCode = nil
            problem = error.localizedDescription
        }
    }
}
