package dev.local.claudeagents

import android.content.Context
import android.graphics.Color
import android.text.Editable
import android.text.Spannable
import android.text.SpannableStringBuilder
import android.text.Spanned
import android.text.TextWatcher
import android.text.style.BackgroundColorSpan
import android.text.style.ForegroundColorSpan
import android.view.Gravity
import android.view.KeyEvent
import android.view.View
import android.view.ViewGroup
import android.view.ViewTreeObserver
import android.view.inputmethod.EditorInfo
import android.view.inputmethod.InputMethodManager
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.ListView
import android.widget.TextView

/** Marks the match the find bar is currently on, so it can be located again in the bound row. */
class CurrentHitSpan(color: Int) : BackgroundColorSpan(color)

/** One stop of the find bar. [itemId] is set for a hit inside a tool bundle
 * (one stop per tool call); otherwise [ordinal] is the n-th match in the row. */
data class SearchHit(val rowId: String, val itemId: String?, val ordinal: Int)

/** Highlights every case-insensitive match of [query] in the TextViews under
 * [root]; the [current]-th one (or all of them when [allCurrent]) stands out. */
fun highlightMatches(root: View, query: String, current: Int, allCurrent: Boolean) {
    var n = 0
    fun walk(v: View) {
        if (v is ViewGroup) {
            for (i in 0 until v.childCount) walk(v.getChildAt(i))
            return
        }
        val tv = v as? TextView ?: return
        val text = tv.text.toString()
        var at = text.indexOf(query, 0, ignoreCase = true)
        if (at < 0) return
        // A copy: the bound CharSequence may be the cached rendering itself.
        val sb = SpannableStringBuilder(tv.text)
        while (at >= 0) {
            val end = at + query.length
            if (allCurrent || n == current) {
                sb.setSpan(CurrentHitSpan(Theme.primary), at, end, Spanned.SPAN_EXCLUSIVE_EXCLUSIVE)
                sb.setSpan(ForegroundColorSpan(Theme.onPrimary), at, end, Spanned.SPAN_EXCLUSIVE_EXCLUSIVE)
            } else {
                sb.setSpan(BackgroundColorSpan(Theme.primary and 0x66FFFFFF), at, end, Spanned.SPAN_EXCLUSIVE_EXCLUSIVE)
            }
            n++
            at = text.indexOf(query, end, ignoreCase = true)
        }
        tv.text = sb
    }
    walk(root)
}

/**
 * Find-in-conversation bar (opened from the ☰ drawer): query, "n/total",
 * older/newer arrows and close. Starts at the newest match.
 */
class ConversationSearch(
    private val context: Context,
    private val adapter: MessageAdapter,
    private val listView: ListView
) {
    private var query = ""
    private var hits: List<SearchHit> = emptyList()
    private var index = -1
    // Rendered strings per row, so typing doesn't re-render all the markdown each keystroke.
    private val cache = HashMap<String, Pair<ChatDisplayRow, List<String>>>()

    private val field = EditText(context)
    private val count = TextView(context)
    val view = LinearLayout(context)

    val isActive: Boolean get() = view.visibility == View.VISIBLE

    init {
        val dp = { v: Int -> Theme.dp(context, v) }
        view.orientation = LinearLayout.HORIZONTAL
        view.gravity = Gravity.CENTER_VERTICAL
        view.setPadding(dp(12), dp(6), dp(8), dp(6))
        view.visibility = View.GONE

        field.hint = "Find in conversation…"
        field.setSingleLine(true)
        field.textSize = 14f
        field.imeOptions = EditorInfo.IME_ACTION_SEARCH
        Theme.styleEditText(field, context)
        view.addView(field, LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f))

        count.textSize = 11f
        count.setTextColor(Theme.muted)
        count.setPadding(dp(8), 0, dp(4), 0)
        view.addView(count)

        fun button(glyph: String, label: String, onClick: () -> Unit) {
            val b = TextView(context)
            b.text = glyph
            b.contentDescription = label
            b.textSize = 18f
            b.gravity = Gravity.CENTER
            b.setTextColor(Theme.onBackground)
            b.background = Theme.rippleOn(Theme.roundedDrawable(Color.TRANSPARENT, context, radiusDp = 20))
            b.setOnClickListener { onClick() }
            view.addView(b, LinearLayout.LayoutParams(dp(40), dp(40)))
        }
        button("↑", "Older match") { step(-1) }
        button("↓", "Newer match") { step(1) }
        button("✕", "Close search") { close() }

        field.addTextChangedListener(object : TextWatcher {
            override fun beforeTextChanged(s: CharSequence?, start: Int, count: Int, after: Int) {}
            override fun onTextChanged(s: CharSequence?, start: Int, before: Int, count: Int) {}
            override fun afterTextChanged(s: Editable?) {
                query = s?.toString() ?: ""
                hits = findHits()
                index = hits.size - 1
                show(scroll = true)
            }
        })
        // Keyboard's search key / Enter walks back through older matches.
        field.setOnEditorActionListener { _, _, event ->
            if (event == null || event.action == KeyEvent.ACTION_DOWN) step(-1)
            true
        }
    }

    fun open() {
        view.visibility = View.VISIBLE
        field.requestFocus()
        field.selectAll()
        field.postDelayed({
            context.getSystemService(InputMethodManager::class.java)?.showSoftInput(field, InputMethodManager.SHOW_IMPLICIT)
        }, 250) // after the drawer has finished sliding away
        query = field.text.toString()
        hits = findHits()
        index = hits.size - 1
        show(scroll = true)
    }

    fun close() {
        context.getSystemService(InputMethodManager::class.java)?.hideSoftInputFromWindow(field.windowToken, 0)
        view.visibility = View.GONE
        hits = emptyList()
        index = -1
        cache.clear()
        adapter.setSearch("", null)
    }

    /** New or changed messages arrived: recount, staying on the same match, without scrolling. */
    fun onItemsChanged() {
        if (!isActive) return
        val was = hits.getOrNull(index)
        hits = findHits()
        index = hits.indexOf(was).let { if (it >= 0) it else hits.size - 1 }
        show(scroll = false)
    }

    private fun step(delta: Int) {
        if (hits.isEmpty()) return
        index = (index + delta + hits.size) % hits.size
        show(scroll = true)
    }

    private fun show(scroll: Boolean) {
        count.text = when {
            query.isEmpty() -> ""
            hits.isEmpty() -> "0/0"
            else -> "${index + 1}/${hits.size}"
        }
        val hit = hits.getOrNull(index)
        adapter.setSearch(query, hit)
        if (scroll && hit != null) scrollTo(hit)
    }

    private fun occurrences(text: String): Int {
        var n = 0
        var at = text.indexOf(query, 0, ignoreCase = true)
        while (at >= 0) {
            n++
            at = text.indexOf(query, at + query.length, ignoreCase = true)
        }
        return n
    }

    private fun findHits(): List<SearchHit> {
        if (query.isEmpty()) return emptyList()
        val out = mutableListOf<SearchHit>()
        for (row in adapter.items) {
            val id = row.id ?: continue
            val tools = row.toolItems
            if (tools != null) {
                for (item in tools) {
                    if (item.callText.contains(query, true) || item.resultText?.contains(query, true) == true) {
                        out.add(SearchHit(id, item.id, 0))
                    }
                }
                continue
            }
            val cached = cache[id]?.takeIf { it.first.text == row.text }
            val texts = cached?.second ?: renderedTexts(row).also { cache[id] = row to it }
            val n = texts.sumOf { occurrences(it) }
            for (i in 0 until n) out.add(SearchHit(id, null, i))
        }
        return out
    }

    // The strings a prose row puts on screen, in view order.
    private fun renderedTexts(row: ChatDisplayRow): List<String> {
        row.attachment?.let { return listOf(it.filename, it.caption) }
        if (row.role == "error") return listOf(row.text)
        val layout = adapter.speechLayoutFor(row) ?: return listOf(row.text)
        return layout.parts.flatMap { part ->
            when (val seg = part.seg) {
                is MdSegment.Text -> listOf(seg.spanned.toString())
                is MdSegment.Table -> seg.header + seg.rows.flatMap { cells ->
                    cells.take(seg.header.size).map { Markdown.renderInline(it).toString() }
                }
            }
        }
    }

    // Jump to the row, then (once laid out) put the matching line a third of the way down.
    private fun scrollTo(hit: SearchHit) {
        val pos = adapter.items.indexOfFirst { it.id == hit.rowId }
        if (pos < 0) return
        listView.setSelectionFromTop(pos, 0)
        listView.viewTreeObserver.addOnPreDrawListener(object : ViewTreeObserver.OnPreDrawListener {
            override fun onPreDraw(): Boolean {
                if (listView.viewTreeObserver.isAlive) listView.viewTreeObserver.removeOnPreDrawListener(this)
                val row = listView.getChildAt(pos - listView.firstVisiblePosition) ?: return true
                val y = currentHitY(row) ?: return true
                listView.setSelectionFromTop(pos, minOf(0, listView.height / 3 - y))
                return true
            }
        })
        listView.invalidate()
    }

    // Y of the current match relative to the top of its row view.
    private fun currentHitY(row: View): Int? {
        fun find(v: View, top: Int): Int? {
            if (v is ViewGroup) {
                for (i in 0 until v.childCount) {
                    val c = v.getChildAt(i)
                    find(c, top + c.top)?.let { return it }
                }
                return null
            }
            val tv = v as? TextView ?: return null
            val text = tv.text as? Spanned ?: return null
            val span = text.getSpans(0, text.length, CurrentHitSpan::class.java).firstOrNull() ?: return null
            val layout = tv.layout ?: return top
            return top + tv.paddingTop + layout.getLineTop(layout.getLineForOffset(text.getSpanStart(span)))
        }
        return find(row, 0)
    }
}
