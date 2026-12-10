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
    readonly property int runningCount: fresh && snapshot ? Number(snapshot.running_jobs || 0) : 0
    readonly property int blockedCount: fresh && snapshot ? Number(snapshot.blocked_jobs || 0) : 0
    readonly property int decisionCount: fresh && snapshot ? Number(snapshot.pending_decisions || 0) : 0
    readonly property int attention: decisionCount + blockedCount
    readonly property var topItem: fresh && snapshot && Array.isArray(snapshot.items) && snapshot.items.length > 0 ? snapshot.items[0] : null

    function open() { opened = true }
    function close() { opened = false }
    function togglePanel() { opened = !opened }
    function launch(command) { close(); if (bar) bar.run(command) }

    function safeJobId(value) {
        const s = String(value || "")
        return /^[0-9a-f]{12}$/.test(s) ? s : ""
    }
    function safeSession(value) {
        const s = String(value || "")
        return /^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$/.test(s) ? s : ""
    }
    function shortLabel(value, maxLen) {
        const clean = String(value || "Worker").replace(/[\r\n\t]+/g, " ").trim()
        if (clean.length <= maxLen) return clean
        return clean.slice(0, Math.max(1, maxLen - 1)).trim() + "…"
    }
    function stageLabel(stage) {
        switch (String(stage || "")) {
        case "awaiting_decision": return "decision"
        case "awaiting_approval": return "approval"
        case "awaiting_answer": return "question"
        case "waiting_dependencies": return "waiting"
        case "cancel_requested": return "stopping"
        default: return String(stage || "active")
        }
    }
    function stageGlyph(stage) {
        switch (String(stage || "")) {
        case "running": return "󰐊"
        case "awaiting_decision":
        case "awaiting_approval":
        case "awaiting_answer":
        case "blocked":
        case "stalled":
        case "interrupted": return "󰀦"
        default: return "󰔟"
        }
    }
    function reattachCommand(item) {
        if (item) {
            const jid = safeJobId(item.job_id)
            if (jid) return "omarchy launch terminal amos-coding-agent --attach-job " + jid
            const sess = safeSession(item.session)
            if (sess) return "omarchy launch terminal amos-coding-agent --session " + sess
        }
        return "omarchy launch terminal amos-coding-agent"
    }
    function barLabel() {
        if (!root.fresh) return "󰚩"
        if (root.attention > 0) return "󰚩 " + root.attention
        if (root.runningCount === 1 && root.topItem) return "󰚩 " + root.shortLabel(root.topItem.label, 20)
        if (root.runningCount > 1) return "󰚩 " + root.runningCount + " running"
        return "󰚩"
    }
    function barTooltip() {
        if (!root.fresh) return "AMOS Cockpit · supervisor offline"
        if (root.topItem) {
            return "AMOS · " + root.stageLabel(root.topItem.stage) + ": " + root.shortLabel(root.topItem.label, 48) + " (click to reattach, right-click for Desktop)"
        }
        return "AMOS Cockpit · idle (click for terminal, right-click for Desktop)"
    }
    function summaryLine() {
        if (!root.fresh) return "Start amosd.service to track background workers."
        if (root.runningCount === 0 && root.blockedCount === 0 && root.decisionCount === 0) {
            return "Idle · no active background jobs"
        }
        const parts = []
        if (root.runningCount > 0) parts.push(root.runningCount + " running")
        if (root.decisionCount > 0) parts.push(root.decisionCount + " decision" + (root.decisionCount === 1 ? "" : "s"))
        if (root.blockedCount > 0) parts.push(root.blockedCount + " needs attention")
        return parts.join(" · ") + " — click a job to reattach"
    }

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
        text: root.barLabel()
        active: root.attention > 0
        tooltipText: root.barTooltip()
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
        contentWidth: Style.space(360)
        contentHeight: body.implicitHeight
        onOpenChanged: if (!open) root.close()
        Column {
            id: body
            width: parent.width
            spacing: Style.space(8)
            Text {
                textFormat: Text.PlainText
                color: Commons.Color.foreground
                width: body.width
                elide: Text.ElideRight
                text: !root.fresh ? "AMOS supervisor offline" : root.snapshot.active_scope === "local" ? "AMOS · Local workstation" : "AMOS · Company " + String(root.snapshot.tenant_id || "").slice(0, 8) + " · " + root.snapshot.continuity
            }
            Text {
                textFormat: Text.PlainText
                color: Commons.Color.muted
                width: body.width
                elide: Text.ElideRight
                text: root.summaryLine()
            }
            Repeater {
                model: root.fresh ? root.snapshot.items.slice(0, 8) : []
                Button {
                    required property var modelData
                    width: body.width
                    bordered: true
                    leftAlign: true
                    active: modelData.stage === "awaiting_decision"
                    iconText: root.stageGlyph(modelData.stage)
                    text: root.stageLabel(modelData.stage) + " · " + root.shortLabel(modelData.label, 34)
                    tooltipText: "Reattach in terminal" + (root.safeJobId(modelData.job_id) ? " · job " + root.safeJobId(modelData.job_id) : "")
                    onClicked: root.launch(root.reattachCommand(modelData))
                }
            }
            Button {
                width: body.width
                bordered: true
                text: root.topItem ? "Reattach top job in terminal" : "Continue in terminal"
                onClicked: root.launch(root.reattachCommand(root.topItem))
            }
            Button {
                width: body.width
                bordered: true
                text: "Open AMOS Desktop"
                onClicked: root.launch("uwsm-app -- amos-desktop")
            }
        }
    }
}
