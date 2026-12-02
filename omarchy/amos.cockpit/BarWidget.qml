import QtQuick
import Quickshell
import Quickshell.Io
import qs.Commons
import qs.Commons as Commons
import qs.Ui

BarWidget {
    id: root
    moduleName: "amos.cockpit"
    implicitWidth: button.implicitWidth
    implicitHeight: button.implicitHeight
    property var snapshot: null
    property bool fresh: false
    property bool opened: false
    readonly property int attention: fresh ? Number(snapshot.pending_decisions) + Number(snapshot.blocked_jobs) : 0

    function open() { opened = true }
    function close() { opened = false }
    function togglePanel() { opened = !opened }
    function launch(command) { close(); if (bar) bar.run(command) }
    function receive(raw) {
        fresh = false
        try {
            const data = JSON.parse(raw)
            const age = Date.now() - data.updated_at * 1000
            if (data.schema_version !== 1 || !Array.isArray(data.items) || !Number.isFinite(age) || age < -5000 || age >= 30000) return
            snapshot = data
            fresh = true
            expiry.interval = Math.max(1, 30000 - age)
            expiry.restart()
        } catch (error) { snapshot = null }
    }
    ShellIpc {
        target: "amos.cockpit"
        function open(): void { root.open() }
        function close(): void { root.close() }
        function toggle(): void { root.togglePanel() }
    }
    Timer { id: expiry; onTriggered: root.fresh = false }
    FileView {
        path: (Quickshell.env("AMOS_STATE_DIR") || ((Quickshell.env("XDG_STATE_HOME") || (Quickshell.env("HOME") + "/.local/state")) + "/amos")) + "/cockpit_status.json"
        watchChanges: true
        printErrors: false
        onFileChanged: reload()
        onLoaded: root.receive(text())
        onLoadFailed: root.fresh = false
    }
    WidgetButton {
        id: button
        anchors.fill: parent
        bar: root.bar
        text: "󰚩" + (root.attention ? " " + root.attention : root.fresh && root.snapshot.running_jobs ? " " + Number(root.snapshot.running_jobs) : "")
        active: root.attention > 0
        tooltipText: "AMOS Cockpit"
        onPressed: function(b) {
            if (b === Qt.RightButton) root.launch("uwsm-app -- amos-desktop")
            else root.togglePanel()
        }
    }
    KeyboardPanel {
        anchorItem: button
        owner: root
        bar: root.bar
        open: root.opened
        contentWidth: Style.space(320)
        contentHeight: body.implicitHeight
        onOpenChanged: if (!open) root.close()
        Column {
            id: body
            width: parent.width
            spacing: Style.space(8)
            Text {
                textFormat: Text.PlainText
                color: Commons.Color.foreground
                text: !root.fresh ? "AMOS supervisor offline" : root.snapshot.active_scope === "local" ? "Local workstation" : "Company · " + String(root.snapshot.tenant_id).slice(0,8) + " · " + root.snapshot.continuity
            }
            Repeater {
                model: root.fresh ? root.snapshot.items.slice(0, 8) : []
                Text {
                    required property var modelData
                    textFormat: Text.PlainText
                    color: Commons.Color.foreground
                    width: body.width
                    elide: Text.ElideRight
                    text: modelData.stage + " · " + modelData.label
                }
            }
            Button { text: "Continue in terminal"; onClicked: root.launch("omarchy launch terminal amos-coding-agent") }
            Button { text: "Open AMOS Desktop"; onClicked: root.launch("uwsm-app -- amos-desktop") }
        }
    }
}
