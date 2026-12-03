package dev.local.claudeagents

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.graphics.drawable.Icon
import android.net.Uri
import android.util.Log
import java.util.concurrent.ConcurrentHashMap

/**
 * Best-effort "Exit": the conversation leaves the live list at once and the
 * request runs in the background. If it fails the conversation is put back
 * and a notification offers Retry.
 */
object ExitLogic {
    private const val TAG = "ExitLogic"
    private const val CHANNEL_ID = "claude_agents_exit"
    private const val NOTIF_ID = 3001

    // The daemon answers as soon as /exit is typed, but claude can take a
    // while to quit (it waits up to 120s), and until then syncs still report
    // the session as live.
    private const val QUIT_GRACE_MS = 130_000L

    private val closing = ConcurrentHashMap<String, Long>() // session id -> hide until
    private val inFlight: MutableSet<String> = ConcurrentHashMap.newKeySet()

    fun isClosing(id: String): Boolean = (closing[id] ?: return false) > System.currentTimeMillis()

    // The user messaged the conversation again, so it may legitimately be live.
    fun forget(id: String) {
        closing.remove(id)
    }

    fun exit(context: Context, sessionId: String, title: String, onDone: () -> Unit = {}) {
        val app = context.applicationContext
        notifications(app).cancel(sessionId, NOTIF_ID)
        if (!inFlight.add(sessionId)) {
            onDone()
            return
        }
        val db = Db.getInstance(app)
        val before = db.getConversation(sessionId)
        closing[sessionId] = Long.MAX_VALUE
        db.setLive(sessionId, null, null)
        Thread {
            try {
                val error = try {
                    RelayClient(app).exit(sessionId)
                    null
                } catch (e: Exception) {
                    // Older daemon builds answer 409 "not live" for a session that already exited.
                    if (e.message?.contains("not live") == true) null else e.message ?: e.javaClass.simpleName
                }
                if (error == null) {
                    closing.replace(sessionId, System.currentTimeMillis() + QUIT_GRACE_MS)
                } else {
                    Log.w(TAG, "exit $sessionId failed: $error")
                    closing.remove(sessionId)
                    if (before?.livePane != null) db.setLive(sessionId, before.livePane, before.liveStatus)
                    notifyFailed(app, sessionId, title, error)
                }
                app.sendBroadcast(Intent(SyncLogic.ACTION_SYNC_COMPLETE).setPackage(app.packageName))
                SyncJobService.scheduleImmediate(app)
            } finally {
                inFlight.remove(sessionId)
                onDone()
            }
        }.apply { name = "ExitSession"; start() }
    }

    private fun notifications(context: Context) = context.getSystemService(NotificationManager::class.java)

    private fun notifyFailed(context: Context, sessionId: String, title: String, error: String) {
        val nm = notifications(context)
        nm.createNotificationChannel(
            NotificationChannel(CHANNEL_ID, "Failed session exits", NotificationManager.IMPORTANCE_DEFAULT),
        )
        // The data URI keeps each conversation's PendingIntents distinct.
        val data = Uri.parse("claudeagents://exit/$sessionId")
        val flags = PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        val retry = PendingIntent.getBroadcast(
            context, 0,
            Intent(context, ExitRetryReceiver::class.java).setData(data)
                .putExtra("session_id", sessionId).putExtra("title", title),
            flags,
        )
        val open = PendingIntent.getActivity(
            context, 0,
            Intent(context, ChatActivity::class.java).setData(data)
                .putExtra("session_id", sessionId).putExtra("title", title),
            flags,
        )
        val detail = "${title.ifBlank { sessionId.take(8) }}\n$error"
        nm.notify(
            sessionId, NOTIF_ID,
            Notification.Builder(context, CHANNEL_ID)
                .setSmallIcon(android.R.drawable.stat_notify_error)
                .setContentTitle("Couldn't exit conversation")
                .setContentText(title.ifBlank { error })
                .setStyle(Notification.BigTextStyle().bigText(detail))
                .setContentIntent(open)
                .setAutoCancel(true)
                .addAction(
                    Notification.Action.Builder(
                        Icon.createWithResource(context, android.R.drawable.ic_popup_sync),
                        "Retry",
                        retry,
                    ).build(),
                )
                .build(),
        )
    }
}

class ExitRetryReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        val id = intent.getStringExtra("session_id") ?: return
        val pending = goAsync()
        ExitLogic.exit(context, id, intent.getStringExtra("title") ?: "") { pending.finish() }
    }
}
