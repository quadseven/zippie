import Foundation
import TearHost

// serveTests blocks its thread and ends the process; the main thread stays
// free for the main actor, where the switch runs.
Thread.detachNewThread {
    serveTests(RelayToggleTest.all.map { AnyTearTest($0) })
}
dispatchMain()
