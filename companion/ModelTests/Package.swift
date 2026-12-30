// swift-tools-version: 6.0
import PackageDescription

// Model tests of ZippieCompanionKit. A package of their own, because the
// toolkit needs macOS 15 and the kit still supports iOS 16 and macOS 13.
let package = Package(
    name: "ModelTests",
    platforms: [.macOS(.v15)],
    dependencies: [
        .package(path: "../ZippieCompanionKit"),
        // 0.4.0, the version package.json pins for the command that drives it.
        .package(url: "https://github.com/anomalyco/tear",
                 revision: "5826b5cf4a0fd8bbbca91c3977c6ddde7ec1e434"),
    ],
    targets: [
        .executableTarget(
            name: "relay-toggle-model",
            dependencies: [
                "ZippieCompanionKit",
                .product(name: "TearHost", package: "tear"),
            ]
        ),
    ]
)
