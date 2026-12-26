package cc.orthrus.wb.drive;

import java.util.ArrayDeque;
import java.util.Deque;
import java.util.List;
import java.util.concurrent.TimeUnit;
import java.util.function.LongSupplier;
import java.util.function.Supplier;

/**
 * One request's input, a step at a time: the next goes in once the game has taken the last and drawn a frame since.
 * The request ends when all are through; or {@link #LIMIT} after it began, by the clock, because a game that draws no
 * frame has no other measure; or as soon as something would reach a screen other than the one it began on. Ended
 * early, for whatever reason, nothing of it is left to happen later and nothing stays held down.
 */
final class Steps {
    static final long LIMIT = TimeUnit.SECONDS.toNanos(10); // the host waits 60 s for an answer unless told otherwise

    private final LongSupplier clock;
    private final Supplier<Object> screen;
    private final Deque<Step> steps = new ArrayDeque<>();
    private WindowInput window; // null while no request's input is going
    private Object began; // the screen the request began on
    private long since;
    private boolean busy, taken, drawn; // a step is under way; the game took it; a frame was drawn since

    interface Step {
        void on(WindowInput window) throws ReflectiveOperationException;
    }

    /** {@code clock} counts nanoseconds; {@code screen} is the screen that is open, or null. */
    Steps(LongSupplier clock, Supplier<Object> screen) {
        this.clock = clock;
        this.screen = screen;
    }

    void start(WindowInput window, List<Step> steps) {
        this.window = window;
        this.steps.addAll(steps);
        began = screen.get();
        since = clock.getAsLong();
        busy = false;
        try {
            window.begin(this::objection);
        } catch (ReflectiveOperationException | RuntimeException | Error failure) {
            throw ended(failure);
        }
    }

    /** A frame was drawn. */
    void frame() {
        drawn = true;
    }

    /**
     * Takes the next step if the game is ready for it, once a tick. Whether the steps are still going: false once the
     * game has taken the last one and drawn a frame since.
     */
    boolean going() {
        if (window == null) {
            return false;
        }
        try {
            check(window.refused());
            if (busy && !(taken && drawn)) {
                if (!taken && window.taken()) {
                    taken = true;
                    drawn = false;
                }
                check(late());
                return true;
            }
            Step step = steps.poll();
            busy = step != null;
            if (busy) {
                taken = false;
                step.on(window);
                check(window.refused());
            } else {
                window.end();
                window = null;
            }
            return busy;
        } catch (ReflectiveOperationException | RuntimeException | Error failure) {
            throw ended(failure);
        }
    }

    /** Why nothing more may go down now, or null. The window asks as it takes a press in and as it hands one out. */
    private String objection() {
        String late = late();
        Object now = screen.get();
        return late != null || now == began ? late
                : "the screen changed before the input was through: " + name(began) + " was open, now " + name(now);
    }

    private String late() {
        return clock.getAsLong() - since < LIMIT ? null
                : "the game did not take the input and draw a frame within " + TimeUnit.NANOSECONDS.toSeconds(LIMIT)
                        + " s; what was left of it is dropped";
    }

    private static void check(String objection) {
        if (objection != null) {
            throw new IllegalStateException(objection);
        }
    }

    private static String name(Object screen) {
        return screen == null ? "no screen" : screen.getClass().getName();
    }

    /** Drops what is left of the request; what to throw for {@code failure}. */
    private RuntimeException ended(Throwable failure) {
        WindowInput left = window;
        window = null;
        steps.clear();
        busy = false;
        try {
            left.stop();
        } catch (ReflectiveOperationException | RuntimeException also) {
            failure.addSuppressed(also);
        }
        if (failure instanceof Error error) {
            throw error;
        }
        return failure instanceof RuntimeException known ? known
                : new IllegalStateException("cannot reach the game's input: " + failure, failure);
    }
}
