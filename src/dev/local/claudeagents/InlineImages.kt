package dev.local.claudeagents

import android.app.Dialog
import android.content.Context
import android.graphics.Color
import android.graphics.ImageDecoder
import android.graphics.drawable.AnimatedImageDrawable
import android.graphics.drawable.Drawable
import android.os.Handler
import android.os.Looper
import android.view.Gravity
import android.view.MotionEvent
import android.view.View
import android.view.ViewGroup
import android.widget.FrameLayout
import android.widget.HorizontalScrollView
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.TextView
import java.io.File
import java.nio.ByteBuffer
import java.security.MessageDigest
import java.util.concurrent.Executors
import kotlin.math.abs
import kotlin.math.roundToInt

/**
 * Inline images/GIFs in the chat. The daemon turns transcript image blocks and local image paths into markdown images
 * (`![alt](/api/v1/media/<key>)`, `![alt](/api/v1/img?p=..)`, or an https URL). Messages are stripped of those tokens
 * (see [extract]) and the images render below the text: one image full-width, two or more as a horizontal carousel.
 * Tapping any of them opens a fullscreen viewer that pages sideways through the whole set. Bytes are cached on disk,
 * decoded with the platform ImageDecoder (animated GIF/WebP play).
 */
object InlineImages {
    private val IMG_RE = Regex("""!\[[^\]\n]*]\(\s*(/api/v1/[^)\s]+|https://[^)\s]+)\s*\)""")
    private val io = Executors.newFixedThreadPool(3)
    private val main = Handler(Looper.getMainLooper())

    fun extract(text: String): Pair<String, List<String>> {
        if (!text.contains("![")) return text to emptyList()
        val urls = IMG_RE.findAll(text).map { it.groupValues[1] }.toList()
        if (urls.isEmpty()) return text to emptyList()
        return text.replace(IMG_RE, "").replace(Regex("\n{3,}"), "\n\n").trim() to urls
    }

    /** For one-line headlines: show "[image]" instead of the markdown. */
    fun placeholder(text: String): String = if (text.contains("![")) text.replace(IMG_RE, "[image]") else text

    private fun cacheFile(context: Context, url: String): File {
        val h = MessageDigest.getInstance("SHA-256").digest(url.toByteArray()).joinToString("") { "%02x".format(it) }.take(32)
        val dir = File(context.cacheDir, "inline-images")
        dir.mkdirs()
        return File(dir, h)
    }

    private fun load(context: Context, url: String, maxPx: Int, done: (Drawable?) -> Unit) {
        val app = context.applicationContext
        io.execute {
            var d: Drawable? = null
            try {
                val f = cacheFile(app, url)
                if (!f.isFile || f.length() == 0L) {
                    val bytes = RelayClient(app).fetchBytes(url)
                    val tmp = File(f.path + ".tmp")
                    tmp.writeBytes(bytes)
                    tmp.renameTo(f)
                }
                d = ImageDecoder.decodeDrawable(ImageDecoder.createSource(ByteBuffer.wrap(f.readBytes()))) { dec, info, _ ->
                    val big = maxOf(info.size.width, info.size.height)
                    if (big > maxPx) dec.setTargetSampleSize((big / maxPx).coerceAtLeast(1))
                }
            } catch (e: Exception) {
                d = null
            }
            main.post { done(d) }
        }
    }

    private fun bind(iv: ImageView, url: String, maxPx: Int, onSize: ((Drawable) -> Unit)? = null) {
        iv.tag = url
        iv.setImageDrawable(null)
        load(iv.context, url, maxPx) { d ->
            if (iv.tag != url) return@load
            if (d == null) { iv.setBackgroundColor(Theme.surfaceContainer); return@load }
            iv.setImageDrawable(d)
            onSize?.invoke(d)
            if (d is AnimatedImageDrawable) { d.repeatCount = AnimatedImageDrawable.REPEAT_INFINITE; d.start() }
        }
    }

    /** The view for a message's images: a single image, or a horizontal carousel for several. */
    fun build(context: Context, urls: List<String>, maxWidth: Int): View {
        val dp = { v: Int -> Theme.dp(context, v) }
        if (urls.size == 1) {
            val iv = ImageView(context)
            iv.scaleType = ImageView.ScaleType.FIT_START
            iv.adjustViewBounds = true
            iv.maxHeight = dp(360)
            iv.layoutParams = LinearLayout.LayoutParams(LinearLayout.LayoutParams.WRAP_CONTENT, dp(160))
            bind(iv, urls[0], maxWidth) { d ->
                val w = d.intrinsicWidth.coerceAtLeast(1)
                val h = d.intrinsicHeight.coerceAtLeast(1)
                val scale = minOf(maxWidth.toFloat() / w, dp(360).toFloat() / h)
                iv.layoutParams = LinearLayout.LayoutParams((w * scale).roundToInt(), (h * scale).roundToInt())
            }
            iv.setOnClickListener { openViewer(context, urls, 0) }
            return iv
        }
        val scroller = CarouselScrollView(context)
        scroller.isHorizontalScrollBarEnabled = false
        val row = LinearLayout(context)
        row.orientation = LinearLayout.HORIZONTAL
        urls.forEachIndexed { i, u ->
            val iv = ImageView(context)
            iv.scaleType = ImageView.ScaleType.CENTER_CROP
            iv.setBackgroundColor(Theme.surfaceContainer)
            val lp = LinearLayout.LayoutParams(dp(200), dp(160))
            if (i > 0) lp.marginStart = dp(8)
            iv.layoutParams = lp
            bind(iv, u, dp(400))
            iv.setOnClickListener { openViewer(context, urls, i) }
            row.addView(iv)
        }
        scroller.addView(row)
        return scroller
    }

    /** Fullscreen sideways pager over [urls], starting at [start]. Tap closes; Back closes. */
    fun openViewer(context: Context, urls: List<String>, start: Int) {
        val dlg = Dialog(context, android.R.style.Theme_Black_NoTitleBar_Fullscreen)
        val dm = context.resources.displayMetrics
        val pageW = dm.widthPixels
        val root = FrameLayout(context)
        root.setBackgroundColor(Color.BLACK)
        val pager = PagerScrollView(context, pageW)
        pager.isHorizontalScrollBarEnabled = false
        val row = LinearLayout(context)
        row.orientation = LinearLayout.HORIZONTAL
        urls.forEach { u ->
            val iv = ImageView(context)
            iv.scaleType = ImageView.ScaleType.FIT_CENTER
            iv.layoutParams = LinearLayout.LayoutParams(pageW, ViewGroup.LayoutParams.MATCH_PARENT)
            iv.setOnClickListener { dlg.dismiss() }
            bind(iv, u, 2400)
            row.addView(iv)
        }
        pager.addView(row, FrameLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.MATCH_PARENT))
        root.addView(pager, FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT))
        val counter = TextView(context)
        counter.setTextColor(Color.WHITE)
        counter.textSize = 14f
        val pad = Theme.dp(context, 14)
        counter.setPadding(pad, pad, pad, pad)
        root.addView(counter, FrameLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT, Gravity.TOP or Gravity.START))
        val update = { i: Int -> counter.text = if (urls.size > 1) "${i + 1} / ${urls.size}" else "" }
        pager.onPage = update
        update(start)
        dlg.setContentView(root)
        dlg.show()
        pager.post { pager.scrollTo(start * pageW, 0) }
    }
}

/** Carousel inside the chat list: claims horizontal drags like TableScrollView so the list/conversation swipe don't steal them. */
class CarouselScrollView(context: Context) : HorizontalScrollView(context) {
    private val slop = android.view.ViewConfiguration.get(context).scaledTouchSlop
    private var downX = 0f
    private var downY = 0f
    private var decided = false

    override fun onTouchEvent(ev: MotionEvent): Boolean {
        when (ev.actionMasked) {
            MotionEvent.ACTION_DOWN -> { downX = ev.x; downY = ev.y; decided = false; parent?.requestDisallowInterceptTouchEvent(true) }
            MotionEvent.ACTION_MOVE -> if (!decided) {
                val dx = ev.x - downX
                val dy = ev.y - downY
                if (abs(dx) > slop || abs(dy) > slop) {
                    decided = true
                    val canScroll = abs(dx) > abs(dy) && canScrollHorizontally(if (dx > 0) -1 else 1)
                    parent?.requestDisallowInterceptTouchEvent(canScroll)
                }
            }
        }
        return super.onTouchEvent(ev)
    }
}

/** Fullscreen pager: horizontal scroll that snaps to whole pages of width [pageW]. */
class PagerScrollView(context: Context, private val pageW: Int) : HorizontalScrollView(context) {
    var onPage: ((Int) -> Unit)? = null
    private var startPage = 0

    override fun onScrollChanged(l: Int, t: Int, oldl: Int, oldt: Int) {
        super.onScrollChanged(l, t, oldl, oldt)
        onPage?.invoke((l.toFloat() / pageW).roundToInt())
    }

    override fun onTouchEvent(ev: MotionEvent): Boolean {
        if (ev.actionMasked == MotionEvent.ACTION_DOWN) startPage = (scrollX.toFloat() / pageW).roundToInt()
        val r = super.onTouchEvent(ev)
        if (ev.actionMasked == MotionEvent.ACTION_UP || ev.actionMasked == MotionEvent.ACTION_CANCEL) {
            val frac = scrollX.toFloat() / pageW
            // a short fling past a third of a page moves one page, otherwise snap back
            val target = when {
                frac - startPage > 0.2f -> startPage + 1
                frac - startPage < -0.2f -> startPage - 1
                else -> startPage
            }.coerceIn(0, (getChildAt(0).width / pageW - 1).coerceAtLeast(0))
            post { smoothScrollTo(target * pageW, 0) }
        }
        return r
    }

    override fun fling(velocityX: Int) { /* snapping handled in onTouchEvent */ }
}
