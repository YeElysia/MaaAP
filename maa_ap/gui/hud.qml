import Quickshell
import Quickshell.Wayland
import Quickshell.Io
import QtQuick

ShellRoot {
    id: root
    property string stateFile: Quickshell.env("MAAAP_HUD_STATE") || "/tmp/maa_ap_hud.json"
    property string targetMonitor: Quickshell.env("MAAAP_HUD_MONITOR") || ""
    property string hudPos: Quickshell.env("MAAAP_HUD_POS") || "top_center"

    property string hudTag: "MaaAP"
    property string hudState: "运行中"
    property string hudDetail: "正在初始化..."
    property string hudAccent: "#38bdf8"
    property bool hudVisible: true

    FileView {
        id: stateView
        path: root.stateFile
        watchChanges: true
        onFileChanged: reload()
        onLoaded: {
            try {
                const raw = text()
                if (!raw) return
                const data = JSON.parse(raw)
                root.hudTag = data.tag || "MaaAP"
                root.hudState = data.title || "MaaAP"
                root.hudDetail = data.detail || ""
                root.hudAccent = data.accent || "#38bdf8"
                root.hudVisible = data.visible !== false
            } catch (e) {}
        }
    }

    Timer {
        interval: 600
        running: true
        repeat: true
        onTriggered: stateView.reload()
    }

    Variants {
        model: Quickshell.screens
        PanelWindow {
            required property var modelData
            screen: modelData
            visible: root.hudVisible && (root.targetMonitor === "" || modelData.name === root.targetMonitor)

            WlrLayershell.layer: WlrLayer.Overlay
            WlrLayershell.namespace: "maaap-hud"
            WlrLayershell.keyboardFocus: WlrKeyboardFocus.None
            exclusionMode: ExclusionMode.Ignore
            color: "transparent"

            // 完全鼠标穿透，绝不拦截游戏点击
            mask: Region {}

            anchors {
                top: root.hudPos !== "bottom_left"
                bottom: root.hudPos === "bottom_left"
                left: root.hudPos === "bottom_left"
                right: root.hudPos === "top_right"
            }

            margins {
                top: root.hudPos === "top_right" ? 72 : 4
                bottom: 54
                left: 16
                right: 16
            }

            implicitWidth: barRect.implicitWidth
            implicitHeight: barRect.implicitHeight

            Rectangle {
                id: barRect
                color: Qt.rgba(0.05, 0.07, 0.10, 0.78)
                radius: 4
                border.color: Qt.rgba(1, 1, 1, 0.10)
                border.width: 1
                implicitWidth: row.implicitWidth + 18
                implicitHeight: 26

                Row {
                    id: row
                    anchors.centerIn: parent
                    spacing: 7

                    Text {
                        text: root.hudTag
                        color: "#4ade80"
                        font.family: "JetBrains Mono, monospace"
                        font.pixelSize: 12
                        font.bold: true
                    }
                    Text {
                        text: "|"
                        color: "#64748b"
                        font.family: "JetBrains Mono, monospace"
                        font.pixelSize: 12
                    }
                    Text {
                        text: root.hudState
                        color: root.hudAccent
                        font.family: "Noto Sans CJK SC, sans-serif"
                        font.pixelSize: 12
                        font.bold: true
                    }
                    Text {
                        visible: root.hudDetail !== ""
                        text: "|"
                        color: "#64748b"
                        font.family: "JetBrains Mono, monospace"
                        font.pixelSize: 12
                    }
                    Text {
                        visible: root.hudDetail !== ""
                        text: root.hudDetail
                        color: "#f1f5f9"
                        font.family: "Noto Sans CJK SC, sans-serif"
                        font.pixelSize: 12
                    }
                }
            }
        }
    }
}
