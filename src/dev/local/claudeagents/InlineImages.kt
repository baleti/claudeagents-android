package dev.local.claudeagents

import android.app.Dialog
import android.content.Context
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.graphics.Color
import android.graphics.ImageDecoder
import android.graphics.drawable.AnimatedImageDrawable
import android.graphics.drawable.BitmapDrawable
import android.graphics.drawable.Drawable
import android.media.ExifInterface
import android.os.Handler
import android.os.Looper
import android.util.LruCache
import android.view.Gravity
import android.view.MotionEvent
import android.view.View
import android.view.ViewGroup
import android.view.ViewTreeObserver
import android.widget.FrameLayout
import android.widget.HorizontalScrollView
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.ListView
import android.widget.TextView
import java.io.File
import java.nio.ByteBuffer
import java.security.MessageDigest
import java.util.WeakHashMap
import java.util.concurrent.Executors
import kotlin.math.abs
import kotlin.math.roundToInt

/**
 * Inline images/GIFs in the chat. The daemon turns transcript image blocks and local image paths into markdown images
 * (`![alt](/api/v1/media/<key>)`, `![alt](/api/v1/img?p=..)`, or an https URL). Messages are stripped of those tokens
 * (see [extract]) and the images render below the text: one image full-width, two or more as a horizontal carousel.
 * Tapping any of them opens a fullscreen viewer that pages sideways through the whole set. Bytes are cached on disk,
 * decoded with the platform ImageDecoder (animated GIF/WebP play).
 *
 * The chat must not move under the reader as images load: a downloaded image gets its final size at bind time (read
 * from the file header, on this thread), and the one resize a first download still needs is anchored (see
 * [resizeInPlace]).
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

    private val sizes = HashMap<String, Pair<Int, Int>>()
    private val bitmaps = object : LruCache<String, Bitmap>(32 * 1024 * 1024) {
        override fun sizeOf(key: String, value: Bitmap) = value.allocationByteCount
    }
    private val anchors = WeakHashMap<ListView, Pair<Int, Int>>()

    /** Upright pixel size of an already downloaded image, from its header only; null when not downloaded yet. */
    private fun cachedSize(context: Context, url: String): Pair<Int, Int>? {
        sizes[url]?.let { return it }
        val f = cacheFile(context, url)
        if (!f.isFile || f.length() == 0L) return null
        val o = BitmapFactory.Options()
        o.inJustDecodeBounds = true
        BitmapFactory.decodeFile(f.path, o)
        if (o.outWidth <= 0 || o.outHeight <= 0) return null
        val turned = try {
            ExifInterface(f.path).getAttributeInt(ExifInterface.TAG_ORIENTATION, 1) >= ExifInterface.ORIENTATION_TRANSPOSE
        } catch (e: Exception) {
            false
        }
        val size = if (turned) o.outHeight to o.outWidth else o.outWidth to o.outHeight
        sizes[url] = size
        return size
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

    private fun bind(iv: ImageView, url: String, maxPx: Int, onLoaded: (() -> Unit)? = null) {
        iv.tag = url
        val key = "$maxPx $url"
        // A still image seen recently is shown at once, so rebinding a row doesn't blink.
        val hit = bitmaps.get(key)
        if (hit != null) { iv.setImageDrawable(BitmapDrawable(iv.resources, hit)); return }
        iv.setImageDrawable(null)
        load(iv.context, url, maxPx) { d ->
            if (d is BitmapDrawable) bitmaps.put(key, d.bitmap)
            if (iv.tag != url) return@load
            if (d == null) { iv.setBackgroundColor(Theme.surfaceContainer); return@load }
            iv.setImageDrawable(d)
            onLoaded?.invoke()
            if (d is AnimatedImageDrawable) { d.repeatCount = AnimatedImageDrawable.REPEAT_INFINITE; d.start() }
        }
    }

    /** The view for a message's images: a single image, or a horizontal carousel for several. */
    fun build(context: Context, urls: List<String>, maxWidth: Int): View {
        val dp = { v: Int -> Theme.dp(context, v) }
        if (urls.size == 1) {
            val iv = ImageView(context)
            iv.scaleType = ImageView.ScaleType.FIT_START
            val fitted = {
                cachedSize(context, urls[0])?.let { (w, h) ->
                    val scale = minOf(maxWidth.toFloat() / w, dp(360).toFloat() / h)
                    LinearLayout.LayoutParams((w * scale).roundToInt(), (h * scale).roundToInt())
                }
            }
            // Not downloaded yet: hold a box about the shape of a landscape screenshot.
            iv.layoutParams = fitted() ?: LinearLayout.LayoutParams(maxWidth, dp(200))
            bind(iv, urls[0], maxWidth) { fitted()?.let { resizeInPlace(iv, it) } }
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

    /**
     * Changes an image's size without moving what is being read. A ListView keeps its first row's top fixed, so an
     * image growing high up would push everything below it away: when the image starts in the upper half of the list,
     * or the list is at its end, the bottom of its row is held still instead (corrected after layout, before drawing).
     */
    private fun resizeInPlace(iv: ImageView, lp: LinearLayout.LayoutParams) {
        val old = iv.layoutParams
        if (old.width == lp.width && old.height == lp.height) return
        var row: View = iv
        var top = 0
        while (row.parent is View && row.parent !is ListView) { top += row.top; row = row.parent as View }
        val list = row.parent as? ListView
        if (list != null && iv.isLaidOut) {
            val last = list.getChildAt(list.childCount - 1)
            val atEnd = list.lastVisiblePosition == list.count - 1 && last != null && last.bottom <= list.height - list.paddingBottom + 2
            if (atEnd || top + row.top < list.height / 2) holdBottom(list, list.getPositionForView(row), row.bottom)
        }
        iv.layoutParams = lp
    }

    /** After the next layout, scrolls so row [position] ends at [bottom] again. Of several requests the lowest row wins. */
    private fun holdBottom(list: ListView, position: Int, bottom: Int) {
        if (position < 0) return
        val pending = anchors[list]
        if (pending != null && pending.first >= position) return
        anchors[list] = position to bottom
        if (pending != null) return
        list.viewTreeObserver.addOnPreDrawListener(object : ViewTreeObserver.OnPreDrawListener {
            override fun onPreDraw(): Boolean {
                if (list.isLayoutRequested) return true
                list.viewTreeObserver.removeOnPreDrawListener(this)
                val (pos, was) = anchors.remove(list) ?: return true
                val child = list.getChildAt(pos - list.firstVisiblePosition) ?: return true
                if (child.bottom != was) list.scrollListBy(child.bottom - was)
                return true
            }
        })
    }

    /**
     * Fullscreen sideways pager over [urls], starting at [start]. Swipe pages, pinch zooms, tap closes (when zoomed in,
     * tap first returns to fit); Back closes.
     */
    fun openViewer(context: Context, urls: List<String>, start: Int) {
        val dlg = Dialog(context, android.R.style.Theme_Black_NoTitleBar_Fullscreen)
        val root = FrameLayout(context)
        root.setBackgroundColor(Color.BLACK)
        val pager = ZoomPagerView(context, start)
        urls.forEach { u ->
            val iv = ImageView(context)
            iv.scaleType = ImageView.ScaleType.FIT_CENTER
            pager.addView(iv, FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT))
            bind(iv, u, 2400)
        }
        root.addView(pager, FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT))
        val counter = TextView(context)
        counter.setTextColor(Color.WHITE)
        counter.textSize = 14f
        val pad = Theme.dp(context, 14)
        counter.setPadding(pad, pad, pad, pad)
        root.addView(counter, FrameLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT, Gravity.TOP or Gravity.START))
        val update = { i: Int -> counter.text = if (urls.size > 1) "${i + 1} / ${urls.size}" else "" }
        pager.onPage = update
        pager.onClose = { dlg.dismiss() }
        update(start)
        dlg.setContentView(root)
        dlg.show()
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
