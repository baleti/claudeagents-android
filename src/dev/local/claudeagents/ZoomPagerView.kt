package dev.local.claudeagents

import android.animation.ValueAnimator
import android.content.Context
import android.view.MotionEvent
import android.view.VelocityTracker
import android.view.View
import android.view.ViewConfiguration
import android.view.animation.DecelerateInterpolator
import android.widget.FrameLayout
import android.widget.ImageView
import kotlin.math.abs
import kotlin.math.hypot

/**
 * Fullscreen image pager with pinch zoom; each child is one full-size FIT_CENTER ImageView page. All touches are handled
 * here (the pages are not clickable). A short drag or a light flick turns the page. Two fingers zoom around their
 * midpoint and drag the picture; one finger pans while zoomed, and pushing on past the picture's edge turns the page.
 */
class ZoomPagerView(context: Context, start: Int) : FrameLayout(context) {
    var onPage: ((Int) -> Unit)? = null
    var onClose: (() -> Unit)? = null

    private val touchSlop = ViewConfiguration.get(context).scaledTouchSlop
    /** Page turns on release once dragged this far, or flicked this fast (px/s) with at least a touch-slop of travel. */
    private val turnDistance = Theme.dp(context, 40).toFloat()
    private val turnVelocity = Theme.dp(context, 200).toFloat()

    private var index = start
    private var dragX = 0f
    private var scale = 1f
    private var panX = 0f
    private var panY = 0f

    private var downX = 0f
    private var downY = 0f
    private var lastX = 0f
    private var lastY = 0f
    private var lastSpan = 0f
    private var moved = false
    private var multi = false
    private var velocity: VelocityTracker? = null
    private var animator: ValueAnimator? = null

    override fun onLayout(changed: Boolean, left: Int, top: Int, right: Int, bottom: Int) {
        super.onLayout(changed, left, top, right, bottom)
        apply()
    }

    private fun apply() {
        for (i in 0 until childCount) {
            val v = getChildAt(i)
            val current = i == index
            v.visibility = if (abs(i - index) <= 1) View.VISIBLE else View.INVISIBLE
            v.scaleX = if (current) scale else 1f
            v.scaleY = v.scaleX
            v.translationX = (i - index) * width + dragX + if (current) panX else 0f
            v.translationY = if (current) panY else 0f
        }
    }

    /** How far the current picture can be panned each way at the current zoom. */
    private fun panLimits(): Pair<Float, Float> {
        val d = (getChildAt(index) as? ImageView)?.drawable
        var w = width.toFloat()
        var h = height.toFloat()
        if (d != null && d.intrinsicWidth > 0 && d.intrinsicHeight > 0) {
            val fit = minOf(w / d.intrinsicWidth, h / d.intrinsicHeight)
            w = d.intrinsicWidth * fit
            h = d.intrinsicHeight * fit
        }
        return maxOf(0f, (w * scale - width) / 2) to maxOf(0f, (h * scale - height) / 2)
    }

    /** Midpoint and mean finger distance from it, ignoring a pointer that is just lifting. */
    private fun focus(ev: MotionEvent): Triple<Float, Float, Float> {
        val skip = if (ev.actionMasked == MotionEvent.ACTION_POINTER_UP) ev.actionIndex else -1
        var x = 0f
        var y = 0f
        var n = 0
        for (i in 0 until ev.pointerCount) if (i != skip) { x += ev.getX(i); y += ev.getY(i); n++ }
        x /= n
        y /= n
        var span = 0f
        for (i in 0 until ev.pointerCount) if (i != skip) span += hypot(ev.getX(i) - x, ev.getY(i) - y)
        return Triple(x, y, span / n)
    }

    override fun onTouchEvent(ev: MotionEvent): Boolean {
        if (ev.actionMasked == MotionEvent.ACTION_DOWN) velocity = VelocityTracker.obtain()
        velocity?.addMovement(ev)
        val (x, y, span) = focus(ev)
        when (ev.actionMasked) {
            MotionEvent.ACTION_DOWN -> {
                animator?.cancel()
                downX = x; downY = y
                moved = false
                multi = false
                rebase(x, y, span)
            }
            MotionEvent.ACTION_POINTER_DOWN -> {
                multi = true
                moved = true
                dragX = 0f
                apply()
                rebase(x, y, span)
            }
            MotionEvent.ACTION_POINTER_UP -> rebase(x, y, span)
            MotionEvent.ACTION_MOVE -> {
                if (!moved) {
                    if (hypot(x - downX, y - downY) <= touchSlop) return true
                    moved = true
                    rebase(x, y, span) // no jump by the slop distance
                    return true
                }
                if (ev.pointerCount > 1) pinch(x, y, span) else drag(x - lastX, y - lastY)
                rebase(x, y, span)
                apply()
            }
            MotionEvent.ACTION_UP -> {
                if (!moved) {
                    performClick()
                    if (scale > 1f) settle(0, true) else onClose?.invoke()
                } else {
                    velocity?.computeCurrentVelocity(1000)
                    val vx = velocity?.xVelocity ?: 0f
                    val flicked = !multi && abs(vx) > turnVelocity && vx * dragX > 0
                    val turn = when {
                        dragX == 0f || !(flicked || abs(dragX) > turnDistance) -> 0
                        // dragged one way then flicked back: stay
                        !flicked && abs(vx) > turnVelocity && vx * dragX < 0 -> 0
                        dragX < 0 -> 1
                        else -> -1
                    }
                    settle(if (index + turn in 0 until childCount) turn else 0, false)
                }
                release()
            }
            MotionEvent.ACTION_CANCEL -> {
                settle(0, false)
                release()
            }
        }
        return true
    }

    override fun performClick(): Boolean = super.performClick()

    private fun rebase(x: Float, y: Float, span: Float) {
        lastX = x; lastY = y; lastSpan = span
    }

    private fun release() {
        velocity?.recycle()
        velocity = null
    }

    private fun pinch(x: Float, y: Float, span: Float) {
        val next = if (lastSpan > 0f) (scale * span / lastSpan).coerceIn(MIN_SCALE, MAX_SCALE) else scale
        val k = next / scale
        // keep the picture point that was under the fingers' midpoint under it
        panX = (x - width / 2f) - (lastX - width / 2f - panX) * k
        panY = (y - height / 2f) - (lastY - height / 2f - panY) * k
        scale = next
        val (mx, my) = panLimits()
        panX = panX.coerceIn(-mx, mx)
        panY = panY.coerceIn(-my, my)
    }

    private fun drag(dx: Float, dy: Float) {
        var rest = dx
        // a page already pulled aside comes back before the picture pans again
        if (dragX != 0f && dragX * rest < 0) {
            val back = if (abs(rest) < abs(dragX)) rest else -dragX
            dragX += back
            rest -= back
        }
        val (mx, my) = panLimits()
        val nx = (panX + rest).coerceIn(-mx, mx)
        rest -= nx - panX
        panX = nx
        panY = (panY + dy).coerceIn(-my, my)
        val noNeighbour = (rest + dragX > 0 && index == 0) || (rest + dragX < 0 && index == childCount - 1)
        dragX += if (noNeighbour) rest * 0.35f else rest
    }

    /** Animate to rest: turn by [turn] pages, and drop back to fit if [reset] or pinched below it. */
    private fun settle(turn: Int, reset: Boolean) {
        animator?.cancel()
        if (turn != 0) {
            index += turn
            dragX += turn * width
            scale = 1f; panX = 0f; panY = 0f
            onPage?.invoke(index)
        }
        val fit = reset || scale < 1f
        val fromDrag = dragX
        val fromScale = scale
        val fromX = panX
        val fromY = panY
        apply()
        animator = ValueAnimator.ofFloat(1f, 0f).apply {
            duration = 180
            interpolator = DecelerateInterpolator()
            addUpdateListener {
                val left = it.animatedValue as Float
                dragX = fromDrag * left
                if (fit) {
                    scale = 1f + (fromScale - 1f) * left
                    panX = fromX * left
                    panY = fromY * left
                }
                apply()
            }
            start()
        }
    }

    override fun onDetachedFromWindow() {
        animator?.cancel()
        super.onDetachedFromWindow()
    }

    private companion object {
        const val MIN_SCALE = 0.8f
        const val MAX_SCALE = 8f
    }
}
