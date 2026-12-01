package dev.local.claudeagents

import android.content.Context
import android.graphics.BitmapFactory
import android.graphics.Color
import android.graphics.Typeface
import android.text.Spanned
import android.text.SpannableStringBuilder
import android.text.TextUtils
import android.text.style.BackgroundColorSpan
import android.text.style.ForegroundColorSpan
import android.view.GestureDetector
import android.view.Gravity
import android.view.MotionEvent
import android.view.View
import android.view.ViewGroup
import android.widget.BaseAdapter
import android.widget.HorizontalScrollView
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.ListView
import android.widget.TableLayout
import android.widget.TableRow
import android.widget.TextView

class MessageAdapter(private val context: Context) : BaseAdapter() {
    var items: List<ChatDisplayRow> = emptyList()
        set(value) {
            field = value
            notifyDataSetChanged()
        }

    // Set once by ChatActivity right after `listView.adapter = this` --
    // needed so setHighlight() below can find the currently-bound View for
    // a given row (if it's on screen right now) without a full
    // notifyDataSetChanged() on every ~60ms highlight tick, which would
    // rebuild every visible row and read as flicker/jank during a read.
    var listView: ListView? = null

    // Read-aloud word-highlight target -- which row, and which character
    // range within that row's OWN text (see ReadAloudController's
    // per-section onWordHighlight). Applied both here (for a cheap direct
    // update when the row is already on screen) and in getView() itself
    // (so scrolling the highlighted row back into view shows the right
    // state immediately, matching how expandedIds already survives
    // recycling).
    private var highlightRowId: String? = null
    private var sentenceRange: IntRange? = null
    private var wordRange: IntRange? = null

    // Sentence = soft tint, word = solid accent -- the same pair the Read
    // Aloud app draws.
    private val sentenceBg = (Theme.primary and 0x00FFFFFF) or 0x44000000
    private fun newSentenceSpans() = arrayOf<Any>(BackgroundColorSpan(sentenceBg))
    private fun newWordSpans() = arrayOf<Any>(BackgroundColorSpan(Theme.primary), ForegroundColorSpan(Theme.onPrimary))

    fun setHighlight(rowId: String?, sentence: IntRange?, word: IntRange?) {
        val previousRowId = highlightRowId
        highlightRowId = rowId
        sentenceRange = sentence
        wordRange = word
        val lv = listView ?: return
        // Moving to a new row leaves the old row's View still showing its
        // last-applied spans (ListView recycles views; confirmed live
        // 2026-09-09) -- re-render it clean first.
        if (previousRowId != null && previousRowId != rowId) renderRowHighlight(lv, previousRowId, null, null)
        renderRowHighlight(lv, rowId, sentence, word)
    }

    // The spans are moved in place inside the row's own Spannable texts:
    // re-setting the text on every tick forced a full measure/layout and
    // read as flicker; adding/removing a span only invalidates.
    private val spanHosts = java.util.IdentityHashMap<android.text.Spannable, Boolean>()
    private var activeSpans: List<Pair<android.text.Spannable, Any>> = emptyList()

    private fun clearSpans() {
        activeSpans.forEach { (h, sp) -> h.removeSpan(sp) }
        activeSpans = emptyList()
    }

    private fun localRange(r: IntRange?, part: SpeechPart): IntRange? {
        if (r == null) return null
        val s = maxOf(r.first, part.start)
        val e = minOf(r.last + 1, part.end)
        return if (s < e) (s - part.start)..(e - part.start - 1) else null
    }

    // Speech layouts are rebuilt from markdown, so keep recent ones: the
    // highlight asks for one on every ~60ms tick.
    private val layoutCache = object : LinkedHashMap<String, Pair<String, SpeechLayout>>(64, 0.75f, true) {
        override fun removeEldestEntry(eldest: MutableMap.MutableEntry<String, Pair<String, SpeechLayout>>?) = size > 64
    }

    /** What a prose row says aloud and where each of its views sits in that
     * text; null for rows that are never read (tool bundles, attachments). */
    fun speechLayoutFor(m: ChatDisplayRow): SpeechLayout? {
        if (m.toolItems != null || m.attachment != null) return null
        val key = m.id ?: return buildSpeechLayout(m)
        layoutCache[key]?.let { if (it.first == m.text) return it.second }
        val built = buildSpeechLayout(m)
        layoutCache[key] = m.text to built
        return built
    }

    private fun buildSpeechLayout(m: ChatDisplayRow): SpeechLayout {
        val text = InlineImages.extract(m.text).first
        return if (m.role == "user") SpeechLayout(text, listOf(SpeechPart(0, text.length, MdSegment.Text(SpannableStringBuilder(text)))))
        else Markdown.speechLayout(text, dimColor = Theme.muted)
    }

    private fun renderRowHighlight(lv: ListView, rowId: String?, sentence: IntRange?, word: IntRange?) {
        if (rowId == null) return
        if (sentence == null && word == null) { clearSpans(); return }
        val pos = items.indexOfFirst { it.id == rowId }
        if (pos < 0) return
        val layout = speechLayoutFor(items[pos]) ?: return
        val childIdx = pos - lv.firstVisiblePosition
        if (childIdx !in 0 until lv.childCount) return
        val holder = lv.getChildAt(childIdx)?.tag as? Holder ?: return
        clearSpans()
        val spans = mutableListOf<Pair<android.text.Spannable, Any>>()
        for ((i, part) in layout.parts.withIndex()) {
            val seg = part.seg as? MdSegment.Text ?: continue
            val sLocal = localRange(sentence, part)
            val wLocal = localRange(word, part)
            if (sLocal == null && wLocal == null) continue
            val tv = holder.body.getChildAt(i) as? TextView ?: continue
            var host = tv.text as? android.text.Spannable
            if (host == null || spanHosts[host] != true) {
                // First tick for this TextView (or it was rebound since):
                // one setText, then every later tick just moves the spans.
                tv.setText(seg.spanned, TextView.BufferType.SPANNABLE)
                host = tv.text as android.text.Spannable
                spanHosts[host] = true
            }
            val h: android.text.Spannable = host
            fun apply(r: IntRange?, made: Array<Any>) {
                if (r == null) return
                val start = r.first.coerceIn(0, h.length)
                val end = (r.last + 1).coerceIn(start, h.length)
                if (start >= end) return
                for (sp in made) { h.setSpan(sp, start, end, Spanned.SPAN_EXCLUSIVE_EXCLUSIVE); spans.add(h to sp) }
            }
            apply(sLocal, newSentenceSpans())
            apply(wLocal, newWordSpans())
        }
        activeSpans = spans
    }

    /** Y (in the list's own coordinates) of character [offset] of row
     * [rowId]'s speech text, or null when that row isn't on screen. */
    private fun offsetTopInList(lv: ListView, rowId: String, offset: Int): Int? {
        val pos = items.indexOfFirst { it.id == rowId }
        if (pos < 0) return null
        val child = lv.getChildAt(pos - lv.firstVisiblePosition) ?: return null
        val holder = child.tag as? Holder ?: return child.top
        val layout = speechLayoutFor(items[pos]) ?: return child.top
        val i = layout.parts.indexOfLast { it.start <= offset }.coerceAtLeast(0)
        val part = layout.parts.getOrNull(i) ?: return child.top
        val target = holder.body.getChildAt(i) ?: return child.top
        var y = 0
        val tl = (target as? TextView)?.layout
        if (tl != null) y = tl.getLineTop(tl.getLineForOffset((offset - part.start).coerceIn(0, target.text.length)))
        var v: View = target
        while (v !== child) { y += v.top; v = v.parent as? View ?: return child.top }
        return child.top + y
    }

    /** Brings character [offset] of row [rowId] to the upper third of the
     * list. With [force] false (auto-follow) it only moves when the spot
     * has drifted out of the comfortable middle band, so a read doesn't
     * nudge the list on every sentence. A row that is off screen is
     * jumped to first, then refined once it has been laid out. */
    fun scrollToOffset(rowId: String, offset: Int, force: Boolean) {
        val lv = listView ?: return
        val pos = items.indexOfFirst { it.id == rowId }
        if (pos < 0) return
        val y = offsetTopInList(lv, rowId, offset)
        if (y != null) {
            if (!force && y in (lv.height / 8)..(lv.height * 2 / 3)) return
            lv.smoothScrollBy(y - lv.height / 3, 300)
            return
        }
        lv.setSelectionFromTop(pos, 0)
        lv.addOnLayoutChangeListener(object : View.OnLayoutChangeListener {
            override fun onLayoutChange(v: View?, l: Int, t: Int, r: Int, b: Int, ol: Int, ot: Int, or2: Int, ob: Int) {
                lv.removeOnLayoutChangeListener(this)
                val y2 = offsetTopInList(lv, rowId, offset) ?: return
                lv.smoothScrollBy(y2 - lv.height / 3, 200)
            }
        })
    }

    private fun withHighlight(text: CharSequence, sentence: IntRange?, word: IntRange?): CharSequence {
        if (sentence == null && word == null) return text
        val sb = SpannableStringBuilder(text)
        fun apply(r: IntRange?, spans: Array<Any>) {
            if (r == null) return
            val start = r.first.coerceIn(0, sb.length)
            val end = (r.last + 1).coerceIn(start, sb.length)
            if (start < end) for (sp in spans) sb.setSpan(sp, start, end, Spanned.SPAN_EXCLUSIVE_EXCLUSIVE)
        }
        apply(sentence, newSentenceSpans())
        apply(word, newWordSpans())
        return sb
    }

    // Which individual tool items (inside a bundle) are currently expanded,
    // keyed by ToolCallItem.id -- the transcript line number, stable across
    // notifyDataSetChanged()/view recycling unlike position (asked for
    // explicitly: "when it just runs commands collapse these messages by
    // default and let user tap on them so they get shown if needed").
    private val expandedIds = mutableSetOf<String>()

    // Find-in-conversation (ConversationSearch): what to highlight, and the match being shown.
    private var searchQuery = ""
    private var searchHit: SearchHit? = null

    fun setSearch(query: String, hit: SearchHit?) {
        if (query == searchQuery && hit == searchHit) return
        searchQuery = query
        searchHit = hit
        notifyDataSetChanged()
    }

    override fun getCount(): Int = items.size
    override fun getItem(position: Int): ChatDisplayRow = items[position]
    override fun getItemId(position: Int): Long = position.toLong()

    // "body" holds a variable number/kind of children per message (plain
    // text segments interleaved with real TableLayout grids for any GFM
    // pipe tables -- see Markdown.kt's MdSegment; or, for a tool bundle,
    // one sub-container per tool item), so unlike role/status it can't be a
    // single recycled TextView; it's cleared and rebuilt fresh on every
    // bind instead. Cheap enough for a chat-sized list.
    private class Holder(val outer: LinearLayout, val bubble: LinearLayout, val role: TextView, val time: TextView, val body: LinearLayout, val status: TextView)

    override fun getView(position: Int, convertView: View?, parent: ViewGroup?): View {
        val view: View
        val holder: Holder
        val dp = { v: Int -> Theme.dp(context, v) }
        if (convertView == null) {
            val outer = LinearLayout(context)
            outer.orientation = LinearLayout.VERTICAL
            outer.setPadding(dp(12), dp(4), dp(12), dp(4))

            val bubble = LinearLayout(context)
            bubble.orientation = LinearLayout.VERTICAL
            val bubblePad = dp(12)
            bubble.setPadding(bubblePad, dp(8), bubblePad, dp(8))

            val role = TextView(context)
            role.setTypeface(Typeface.MONOSPACE, Typeface.BOLD)
            role.textSize = 11f
            role.id = View.generateViewId()

            val time = TextView(context)
            time.setTypeface(Typeface.MONOSPACE, Typeface.NORMAL)
            time.textSize = 9f
            time.setTextColor(Theme.muted)
            time.maxLines = 1
            // END_OF(role)+ALIGN_PARENT_END makes this view span the gap, so the
            // text itself must be end-aligned to land at the far right.
            time.gravity = Gravity.END

            // Role label left, timestamp pinned top-right (smaller font);
            // RelativeLayout so the timestamp stays right-aligned even in a
            // shrink-wrapped short bubble, never overlapping the label.
            val header = android.widget.RelativeLayout(context)
            header.addView(role, android.widget.RelativeLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT))
            val timeLp = android.widget.RelativeLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT)
            timeLp.addRule(android.widget.RelativeLayout.ALIGN_PARENT_END)
            timeLp.addRule(android.widget.RelativeLayout.END_OF, role.id)
            timeLp.addRule(android.widget.RelativeLayout.ALIGN_BASELINE, role.id)
            timeLp.marginStart = dp(14)
            header.addView(time, timeLp)
            bubble.addView(header, LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT))

            val body = LinearLayout(context)
            body.orientation = LinearLayout.VERTICAL
            bubble.addView(body)

            val status = TextView(context)
            status.textSize = 11f
            status.setPadding(0, dp(3), 0, 0)
            bubble.addView(status)

            outer.addView(bubble)
            view = outer
            holder = Holder(outer, bubble, role, time, body, status)
            view.tag = holder
        } else {
            view = convertView
            holder = view.tag as Holder
        }

        val m = items[position]
        val items0 = m.toolItems
        val isBundle = items0 != null
        val isAttachment = m.attachment != null
        // "user" is a real human-typed message. A tool result is *also*
        // wire-formatted as a `type: "user"` transcript line (see the
        // daemon's parse_transcript_line) but reclassified server-side to
        // role "tool_result" -- it's the output of a Bash/Read/etc call
        // being fed back to Claude, not something the human said, and
        // rendering it as a "YOU" bubble read as exactly backwards
        // (reported live 2026-09-05: a daemon status printout the model
        // itself produced was showing as if the user had typed it).
        val isUser = !isBundle && m.role == "user"
        // Claude Code's own synthetic error turn (see the daemon's
        // parse_transcript_line / RelayClient.errorType) -- used to render
        // as an ordinary CLAUDE bubble reading "Prompt is too long" with no
        // indication anything unusual had happened or that anything could
        // be done about it (reported live 2026-09-07/08). Rendered instead
        // as a distinct warning bubble, with a one-tap Compact action for
        // the context-limit case specifically.
        val isError = !isBundle && m.role == "error"
        val maxWidth = (context.resources.displayMetrics.widthPixels * 0.86).toInt()

        holder.bubble.layoutParams = LinearLayout.LayoutParams(LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT)
        holder.bubble.minimumWidth = 0
        holder.bubble.background = Theme.roundedDrawable(
            when {
                isError -> Theme.errorContainer
                isUser -> Theme.surfaceContainer
                isBundle -> Theme.bg
                else -> Theme.surface
            },
            context,
            strokeColor = when {
                isError -> Theme.error
                isUser -> Theme.primary and 0x55FFFFFF.toInt()
                isBundle -> Theme.outlineVariant and 0x88FFFFFF.toInt()
                else -> Theme.outlineVariant
            }
        )
        holder.outer.gravity = if (isUser) Gravity.END else Gravity.START
        // Copy/Read-aloud menu -- a single tap (asked for explicitly:
        // "should appear when i tap any message once rather than long
        // press" -- was long-press until 2026-09-08) -- only on a plain
        // prose row (user/assistant/error text), not a tool-call bundle
        // (those already use a tap on each item to expand/collapse it
        // individually -- a second, competing tap gesture on the same
        // bubble would be confusing) and not an attachment (nothing
        // textual worth reading, and its own Download text has its own
        // tap target).
        val wantsMessageMenu = !isBundle && !isAttachment && m.text.isNotBlank()

        holder.role.text = when {
            isError -> when (m.errorType) {
                "context_limit" -> "CONTEXT LIMIT"
                "rate_limit" -> "RATE LIMIT"
                else -> "ERROR"
            }
            isUser -> "YOU"
            isBundle -> when {
                items0.size > 1 -> "TOOLS (${items0.size})"
                items0[0].isStandaloneResult -> "RESULT"
                else -> "TOOL"
            }
            else -> "CLAUDE"
        }
        holder.role.setTextColor(when {
            isError -> Theme.error
            isUser -> Theme.primary
            isBundle -> Theme.muted
            else -> Theme.secondary
        })

        holder.time.text = if (m.tsMs > 0L) Fmt.stamp(m.tsMs) else ""

        holder.body.removeAllViews()
        if (isError) {
            val tv = plainTextView(m.text, maxWidth)
            tv.setTextColor(Theme.onBackground)
            holder.body.addView(tv)
        } else if (isAttachment) {
            holder.body.addView(buildAttachmentView(m, maxWidth))
        } else if (isBundle) {
            items0.forEachIndexed { idx, item ->
                val key = item.id
                // The tool call holding the current search match shows itself expanded.
                val expanded = expandedIds.contains(key) || searchHit?.itemId == key
                val itemContainer = LinearLayout(context)
                itemContainer.orientation = LinearLayout.VERTICAL
                if (idx > 0) itemContainer.setPadding(0, dp(6), 0, 0)
                itemContainer.addView(buildItemHeadlineRow(item, expanded, maxWidth))
                val itemImgs = InlineImages.extract(if (item.isStandaloneResult) item.callText else (item.resultText ?: "")).second
                if (itemImgs.isNotEmpty()) itemContainer.addView(InlineImages.build(context, itemImgs, maxWidth))
                // Only the paired *result* is genuinely separate content
                // from what the headline row already shows -- expanding
                // that row itself now reveals the full call (or, for a
                // standalone result, the full result), so it's never
                // rendered a second time here (was showing the full text
                // twice: once truncated as the headline, once again in
                // full right below it).
                if (expanded && !item.isStandaloneResult && item.resultText != null) {
                    val tv = plainTextView(renderResultText(InlineImages.placeholder(item.resultText)), maxWidth)
                    tv.setTypeface(Typeface.MONOSPACE, Typeface.NORMAL)
                    tv.textSize = 12f
                    tv.setTextColor(Theme.onSurfaceVariant)
                    tv.setPadding(0, dp(4), 0, 0)
                    itemContainer.addView(tv)
                }
                itemContainer.isClickable = true
                itemContainer.background = Theme.rippleOn(Theme.roundedDrawable(Color.TRANSPARENT, context, radiusDp = 4))
                itemContainer.setOnClickListener {
                    if (expanded) expandedIds.remove(key) else expandedIds.add(key)
                    notifyDataSetChanged()
                }
                holder.body.addView(itemContainer)
            }
        } else {
            // Every part of the speech layout becomes one view in order (a
            // text block or a table), which is what lets the read-aloud
            // highlight find its TextView by index. The row being read
            // gets its current sentence/word baked in on (re)bind.
            val layout = speechLayoutFor(m)!!
            val reading = m.id == highlightRowId
            for (part in layout.parts) {
                when (val seg = part.seg) {
                    is MdSegment.Text -> {
                        val text = if (reading) withHighlight(seg.spanned, localRange(sentenceRange, part), localRange(wordRange, part)) else seg.spanned
                        holder.body.addView(plainTextView(text, maxWidth))
                    }
                    is MdSegment.Table -> holder.body.addView(buildTableView(seg))
                }
            }
            val imgs = InlineImages.extract(m.text).second
            if (imgs.isNotEmpty()) holder.body.addView(InlineImages.build(context, imgs, maxWidth))
        }

        if (searchQuery.isNotEmpty()) {
            val hit = searchHit?.takeIf { it.rowId == m.id }
            if (isBundle) {
                items0.forEachIndexed { idx, item ->
                    highlightMatches(holder.body.getChildAt(idx), searchQuery, -1, hit?.itemId == item.id)
                }
            } else {
                highlightMatches(holder.body, searchQuery, hit?.ordinal ?: -1, false)
            }
        }

        // Single tap opens Copy/Read-aloud; long-press (or double-tap) on a
        // word instead selects it and hands off to the platform's normal
        // text-selection controls -- drag handles, extend-selection, and
        // (since the TextView is selectable, see plainTextView) Android's
        // built-in Smart Text Selection, which expands a long-press/
        // double-tap to grab a whole recognized URL/email/etc in one go
        // instead of stopping at internal punctuation (asked for
        // explicitly 2026-09-09: "when selecting hyperlinks have that
        // entire hyperlink select at once").
        //
        // Getting both gestures out of ONE selectable TextView needed a
        // real GestureDetector rather than a plain OnClickListener:
        // View.OnClickListener/performClick() and a selectable TextView's
        // own touch handling fight over the same first tap (confirmed
        // live 2026-09-08 -- opening the menu took two taps, since the
        // first one was consumed just focusing the view). A GestureDetector
        // fed through OnTouchListener sees every raw MotionEvent in
        // parallel -- onSingleTapConfirmed only fires once it's sure the
        // gesture wasn't the start of a double-tap/long-press, and
        // returning false from the listener still lets the SAME events
        // reach the TextView's own Editor afterward for selection.
        if (wantsMessageMenu) {
            // Tracked from ACTION_DOWN, in holder.bubble's own local
            // space, converted from whichever child view actually
            // received the touch (the listener below is shared across
            // the bubble and every one of its body children) -- lets the
            // popup open right where the finger was instead of always at
            // the bubble's own top/bottom edge (asked for explicitly
            // 2026-09-12).
            var tapX = 0f
            var tapY = 0f
            var tapView: View? = null
            val tapDetector = GestureDetector(context, object : GestureDetector.SimpleOnGestureListener() {
                override fun onDown(e: MotionEvent) = true // required for onSingleTapConfirmed to ever fire
                override fun onSingleTapConfirmed(e: MotionEvent): Boolean {
                    val link = (tapView as? TextView)?.let { linkAt(it, e.x, e.y) }
                    if (link != null) { link.open(context); return true }
                    showMessageMenu(holder.bubble, tapX, tapY, m)
                    return true
                }
            })
            val touchListener = View.OnTouchListener { v, event ->
                if (event.actionMasked == MotionEvent.ACTION_DOWN) {
                    tapView = v
                    val vLoc = IntArray(2)
                    v.getLocationOnScreen(vLoc)
                    val bubbleLoc = IntArray(2)
                    holder.bubble.getLocationOnScreen(bubbleLoc)
                    tapX = event.x + (vLoc[0] - bubbleLoc[0])
                    tapY = event.y + (vLoc[1] - bubbleLoc[1])
                }
                tapDetector.onTouchEvent(event)
                false
            }
            holder.bubble.setOnTouchListener(touchListener)
            for (i in 0 until holder.body.childCount) {
                holder.body.getChildAt(i).setOnTouchListener(touchListener)
            }
        } else {
            holder.bubble.setOnTouchListener(null)
            for (i in 0 until holder.body.childCount) {
                holder.body.getChildAt(i).setOnTouchListener(null)
            }
        }

        holder.status.text = m.status ?: ""
        holder.status.setTextColor(Theme.muted)
        holder.status.visibility = if (m.status == null) View.GONE else View.VISIBLE
        return view
    }

    private fun showMessageMenu(anchor: View, tapX: Float, tapY: Float, m: ChatDisplayRow) {
        val activity = context as? ChatActivity ?: return
        // Only a synced transcript row has a line number to restore to
        // (not an "outbox_<id>" one that hasn't landed yet).
        val line = m.id?.toIntOrNull()
        val options = mutableListOf("Copy message", "Read aloud from here")
        // Claude Code only rewinds to your own prompts, so only offer it on those.
        if (line != null && m.role == "user") options.add("Restore conversation to here")
        Theme.showMenu(context, anchor, options, tapX.toInt(), tapY.toInt()) { choice ->
            when (choice) {
                "Restore conversation to here" -> if (line != null) activity.restoreConversationTo(line)
                "Copy message" -> activity.copyMessage(m.text)
                "Read aloud from here" -> m.id?.let { activity.readAloudFrom(it) }
            }
        }
    }

    // Headline shown for one tool item when its bundle is collapsed. Most
    // tools already put the useful bit inline in the first line ("→
    // Read(`path`)" etc); Bash is the exception -- its command sits on
    // *line 3* of the fenced ```bash block (see the daemon's
    // summarize_tool_use), so a plain first-line grab would just show
    // "→ Bash" with no hint what it ran. Pull the actual first command
    // line out instead (asked for explicitly: "when bash is called show
    // at least first line or something in the collapsed view").
    private fun headlineFor(item: ToolCallItem): CharSequence {
        val headline = when {
            item.isStandaloneResult ->
                "[result] " + (InlineImages.placeholder(item.callText).lineSequence().firstOrNull() ?: "")
            item.callText.startsWith("→ Bash") -> {
                val cmdLine = item.callText.lineSequence().drop(2).firstOrNull { it.isNotBlank() }?.trim()
                if (cmdLine != null) "→ Bash: $cmdLine" else "→ Bash"
            }
            else -> item.callText.lineSequence().firstOrNull() ?: item.callText
        }
        return Markdown.renderInline(headline)
    }

    // The one line/block that toggles between collapsed and expanded for
    // one tool item inside a bundle, plus a trailing "<N>L ▸/▾" chip
    // (asked for explicitly: "add + - lines changed next to the collapsed
    // views"). Collapsed shows a single truncated line; expanded shows the
    // *same* text in full instead of appending a second copy below it
    // (reported: "Edit (/path/to/file)" was appearing once truncated, then
    // again in full right underneath -- confusing). Tapping this item's
    // own container toggles just this item, not the whole bundle.
    private fun buildItemHeadlineRow(item: ToolCallItem, expanded: Boolean, maxWidth: Int): View {
        val dp = { v: Int -> Theme.dp(context, v) }
        val row = LinearLayout(context)
        row.orientation = LinearLayout.HORIZONTAL
        row.gravity = if (expanded) Gravity.TOP else Gravity.CENTER_VERTICAL

        val label = TextView(context)
        label.maxWidth = maxWidth
        if (expanded) {
            label.maxLines = Int.MAX_VALUE
            label.ellipsize = null
            label.textSize = 12f
            label.setTypeface(Typeface.MONOSPACE, Typeface.NORMAL)
            label.setTextColor(Theme.onSurfaceVariant)
            label.text = if (item.isStandaloneResult) renderResultText(InlineImages.placeholder(item.callText)) else fullCallText(item.callText)
        } else {
            label.maxLines = 1
            label.ellipsize = TextUtils.TruncateAt.END
            label.textSize = 13f
            label.setTypeface(Typeface.MONOSPACE, Typeface.ITALIC)
            label.setTextColor(Theme.muted)
            label.text = headlineFor(item)
        }
        row.addView(label, LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f))

        val resultBody = item.resultText ?: if (item.isStandaloneResult) item.callText else null
        val chip = TextView(context)
        chip.textSize = 11f
        chip.setTypeface(Typeface.MONOSPACE, Typeface.NORMAL)
        chip.setTextColor(Theme.muted)
        chip.setPadding(dp(6), 0, 0, 0)
        chip.text = buildString {
            if (resultBody != null) {
                append(resultBody.count { it == '\n' } + 1)
                append("L ")
            }
            append(if (expanded) "▾" else "▸")
        }
        row.addView(chip)
        return row
    }

    // Full (untruncated) call text, syntax-highlighted the same way a
    // normal Claude message is -- a tool call is plain text apart from
    // Bash's ```bash fence (see summarize_tool_use), so this only ever
    // produces MdSegment.Text in practice; Table is handled anyway since
    // Markdown.renderSegments is the same general-purpose pipeline.
    private fun fullCallText(callText: String): CharSequence {
        val out = SpannableStringBuilder()
        for (seg in Markdown.renderSegments(callText, dimColor = Theme.muted)) {
            if (seg is MdSegment.Text) {
                if (out.isNotEmpty()) out.append("\n")
                out.append(seg.spanned)
            }
        }
        return out
    }

    // A tool result was rendering as a flat, uncolored wall of text --
    // unlike a call, results never went through Markdown/SyntaxHighlight
    // at all (reported: reading a .kt file showed every line prefixed with
    // its `cat -n`-style line number and no syntax coloring). Applied
    // per-line here rather than through Markdown.renderSegments since a
    // result isn't markdown -- it's raw tool output (file contents, command
    // stdout, etc) that may itself contain ``` or other characters that
    // would otherwise be misparsed as formatting. The leading line-number
    // gutter Read emits (e.g. "   42\t") is dimmed separately from the
    // code itself, the way a real code viewer's gutter reads.
    private val LINE_NUMBER_PREFIX = Regex("""^(\s*\d+)(\t)""")

    private fun renderResultText(text: String): CharSequence {
        val out = SpannableStringBuilder()
        val lines = text.split("\n")
        for ((i, line) in lines.withIndex()) {
            val m = LINE_NUMBER_PREFIX.find(line)
            if (m != null) {
                val start = out.length
                out.append(m.value)
                out.setSpan(ForegroundColorSpan(Theme.muted), start, out.length, 0)
                SyntaxHighlight.append(out, line.substring(m.value.length))
            } else {
                SyntaxHighlight.append(out, line)
            }
            if (i != lines.lastIndex) out.append("\n")
        }
        return out
    }

    // Image: an actual decoded thumbnail (android.graphics.BitmapFactory,
    // the platform's own decoder -- not a third-party library, matching
    // what was asked for explicitly: "use only trusted libraries"). Any
    // other mime type: a filename/size card, same as an image with no
    // local copy yet (still uploading, or a fresh install with nothing
    // cached locally). Either way a Download action saves a real copy via
    // MediaStore.Downloads (see ChatActivity.downloadAttachment).
    private fun buildAttachmentView(m: ChatDisplayRow, maxWidth: Int): View {
        val dp = { v: Int -> Theme.dp(context, v) }
        val info = m.attachment ?: return LinearLayout(context)
        val container = LinearLayout(context)
        container.orientation = LinearLayout.VERTICAL

        val bitmap = if (info.mimeType.startsWith("image/") && info.localPath != null) {
            decodeSampledBitmap(info.localPath, maxWidth, dp(320))
        } else null

        if (bitmap != null) {
            val iv = ImageView(context)
            iv.setImageBitmap(bitmap)
            iv.adjustViewBounds = true
            iv.scaleType = ImageView.ScaleType.FIT_CENTER
            iv.maxWidth = maxWidth
            iv.maxHeight = dp(320)
            container.addView(iv)
        } else {
            container.addView(buildAttachmentFileRow(info, dp))
        }

        if (info.caption.isNotEmpty()) {
            val cap = plainTextView(info.caption, maxWidth)
            cap.setPadding(0, dp(4), 0, 0)
            container.addView(cap)
        }

        val downloadBtn = TextView(context)
        downloadBtn.text = "⬇ Download"
        downloadBtn.textSize = 12f
        downloadBtn.setTextColor(Theme.primary)
        downloadBtn.setPadding(0, dp(6), 0, 0)
        downloadBtn.setOnClickListener {
            (context as? ChatActivity)?.downloadAttachment(info.localPath, info.attachmentId, info.filename, info.mimeType)
        }
        container.addView(downloadBtn)
        return container
    }

    private fun buildAttachmentFileRow(info: AttachmentInfo, dp: (Int) -> Int): View {
        val row = LinearLayout(context)
        row.orientation = LinearLayout.HORIZONTAL
        row.gravity = Gravity.CENTER_VERTICAL
        val icon = TextView(context)
        icon.text = if (info.mimeType.startsWith("image/")) "🖼" else "📄"
        icon.textSize = 22f
        row.addView(icon)
        val labelCol = LinearLayout(context)
        labelCol.orientation = LinearLayout.VERTICAL
        val name = TextView(context)
        name.text = info.filename
        name.textSize = 13f
        name.setTextColor(Theme.onBackground)
        name.maxLines = 2
        name.ellipsize = TextUtils.TruncateAt.MIDDLE
        labelCol.addView(name)
        val size = TextView(context)
        size.text = formatBytes(info.size)
        size.textSize = 11f
        size.setTextColor(Theme.muted)
        labelCol.addView(size)
        val labelParams = LinearLayout.LayoutParams(LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT)
        labelParams.marginStart = dp(8)
        row.addView(labelCol, labelParams)
        return row
    }

    private fun formatBytes(size: Long): String {
        if (size < 1024) return "$size B"
        val kb = size / 1024.0
        if (kb < 1024) return "%.1f KB".format(kb)
        return "%.1f MB".format(kb / 1024.0)
    }

    // Decodes at a size just large enough for this bubble, not the file's
    // full resolution -- a multi-megapixel photo shouldn't cost tens of MB
    // of decoded bitmap memory just to show a small thumbnail. Standard
    // two-pass BitmapFactory pattern: measure bounds only, pick the
    // smallest power-of-two inSampleSize that still covers the target box,
    // then decode for real at that scale.
    private fun decodeSampledBitmap(path: String, maxWidthPx: Int, maxHeightPx: Int): android.graphics.Bitmap? {
        return try {
            val bounds = BitmapFactory.Options().apply { inJustDecodeBounds = true }
            BitmapFactory.decodeFile(path, bounds)
            if (bounds.outWidth <= 0 || bounds.outHeight <= 0) return null
            var sample = 1
            while (bounds.outWidth / (sample * 2) >= maxWidthPx && bounds.outHeight / (sample * 2) >= maxHeightPx) {
                sample *= 2
            }
            val opts = BitmapFactory.Options().apply { inSampleSize = sample }
            BitmapFactory.decodeFile(path, opts)
        } catch (e: Exception) {
            null
        }
    }

    private fun linkAt(tv: TextView, x: Float, y: Float): LinkSpan? {
        val text = tv.text as? android.text.Spanned ?: return null
        val layout = tv.layout ?: return null
        val px = x - tv.totalPaddingLeft + tv.scrollX
        val py = y - tv.totalPaddingTop + tv.scrollY
        if (py < 0 || py > layout.height) return null
        val off = layout.getOffsetForHorizontal(layout.getLineForVertical(py.toInt()), px)
        return text.getSpans(off, off, LinkSpan::class.java).firstOrNull()
    }

    private fun plainTextView(content: CharSequence, maxWidth: Int): TextView {
        val dp = { v: Int -> Theme.dp(context, v) }
        val tv = TextView(context)
        tv.textSize = 14f
        tv.setLineSpacing(dp(2).toFloat(), 1f)
        // Selectable again (see the GestureDetector wiring in getView,
        // which is what makes single-tap-for-menu and native long-press
        // selection coexist without the earlier two-taps-needed bug).
        tv.setTextIsSelectable(true)
        tv.setPadding(0, dp(3), 0, 0)
        tv.setTextColor(Theme.onBackground)
        tv.maxWidth = maxWidth
        tv.text = content
        return tv
    }

    // A grid line color peeking through 1px margins around each cell --
    // TableLayout/TableRow have no border-drawing of their own, and this
    // is the plain-platform way to fake one without a 9-patch asset.
    private fun buildTableView(table: MdSegment.Table): View {
        val dp = { v: Int -> Theme.dp(context, v) }
        val container = LinearLayout(context)
        container.orientation = LinearLayout.VERTICAL
        container.setPadding(0, dp(4), 0, dp(4))

        val grid = TableLayout(context)
        grid.setBackgroundColor(Theme.outlineVariant)
        grid.setPadding(dp(1), dp(1), dp(1), dp(1))

        fun addRow(cells: List<String>, isHeader: Boolean) {
            val row = TableRow(context)
            for (c in cells) {
                val cell = TextView(context)
                cell.text = if (isHeader) c else Markdown.renderInline(c)
                cell.textSize = 12f
                cell.setTextColor(Theme.onBackground)
                cell.setTypeface(Typeface.MONOSPACE, if (isHeader) Typeface.BOLD else Typeface.NORMAL)
                cell.setPadding(dp(8), dp(5), dp(8), dp(5))
                cell.setBackgroundColor(if (isHeader) Theme.surfaceContainer else Theme.surface)
                val lp = TableRow.LayoutParams(TableRow.LayoutParams.WRAP_CONTENT, TableRow.LayoutParams.WRAP_CONTENT)
                lp.setMargins(dp(1), dp(1), dp(1), dp(1))
                cell.layoutParams = lp
                row.addView(cell)
            }
            grid.addView(row)
        }

        addRow(table.header, true)
        for (r in table.rows) {
            val padded = when {
                r.size < table.header.size -> r + List(table.header.size - r.size) { "" }
                r.size > table.header.size -> r.take(table.header.size)
                else -> r
            }
            addRow(padded, false)
        }

        // Table columns are WRAP_CONTENT with no cap, so a wide table (many
        // columns, or long cell content) can render wider than the screen
        // -- reported 2026-09-11 as unreadable with no way to see the rest.
        // A HorizontalScrollView here just lets that overflow be panned to
        // instead of silently clipped; it never fires for a table that
        // already fits, since a ScrollView with no scrollable excess is a
        // no-op wrapper.
        val scroller = TableScrollView(context)
        scroller.isFillViewport = false
        scroller.overScrollMode = View.OVER_SCROLL_IF_CONTENT_SCROLLS
        scroller.addView(grid, ViewGroup.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT))
        container.addView(scroller)
        return container
    }
}
