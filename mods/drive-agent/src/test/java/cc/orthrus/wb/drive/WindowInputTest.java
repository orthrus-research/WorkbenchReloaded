package cc.orthrus.wb.drive;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertNotNull;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertSame;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

import java.util.ArrayDeque;
import java.util.Deque;

import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;

/** WindowInput before a window of the test's own, shaped as LWJGLY 2.3's bridge is (its key event as 2.8's). */
class WindowInputTest {
    public record MouseEvent(int button, boolean pressed, float x, float y, float dx, float dy, float wheel,
                             long timestampNs) {}

    public record KeyEvent(int scancode, int key, boolean pressed, boolean repeat, char character, long timestampNs,
                           int mods) {}

    public interface Bridge {
        MouseEvent nextMouseEvent();

        KeyEvent nextKeyEvent();

        int queuedMouseEvents();

        int queuedKeyEvents();

        boolean mouseButtonDown(int button);

        boolean keyDown(int scancode);

        float mouseX();

        float mouseY();

        boolean mouseInside();

        void mousePosition(float x, float y);

        int height();

        void swapBuffers();
    }

    static final class Window implements Bridge {
        final Deque<MouseEvent> mouse = new ArrayDeque<>();
        float x = 5, y = 6;

        @Override
        public MouseEvent nextMouseEvent() {
            return mouse.poll();
        }

        @Override
        public KeyEvent nextKeyEvent() {
            return null;
        }

        @Override
        public int queuedMouseEvents() {
            return mouse.size();
        }

        @Override
        public int queuedKeyEvents() {
            return 0;
        }

        @Override
        public boolean mouseButtonDown(int button) {
            return false;
        }

        @Override
        public boolean keyDown(int scancode) {
            return false;
        }

        @Override
        public float mouseX() {
            return x;
        }

        @Override
        public float mouseY() {
            return y;
        }

        @Override
        public boolean mouseInside() {
            return false;
        }

        @Override
        public void mousePosition(float toX, float toY) {
            x = toX;
            y = toY;
        }

        @Override
        public int height() {
            return 480;
        }

        @Override
        public void swapBuffers() {
            throw new IllegalStateException("lost");
        }
    }

    private final Window window = new Window();
    private Bridge game;
    private WindowInput input;

    @BeforeEach
    void stand() throws ReflectiveOperationException {
        game = (Bridge) WindowInput.before(window, Bridge.class);
        input = WindowInput.of(game);
        assertNotNull(input);
        assertNull(WindowInput.of(window));
    }

    @Test
    void theGameTurnsThePixelBackIntoTheCoordinateAskedFor() {
        for (int pixels : new int[] {427, 480, 854, 1080, 1919, 1920}) {
            for (int scale = 1; scale <= 4; scale++) {
                int scaled = (pixels + scale - 1) / scale; // as ScaledResolution rounds
                for (int at = 0; at < scaled; at++) {
                    int pixel = WindowInput.pixel(at, scaled, pixels);
                    assertEquals(at, pixel * scaled / pixels, pixels + " at scale " + scale);
                    assertTrue(pixel >= 0 && pixel < pixels);
                }
            }
        }
    }

    @Test
    void thePointerMovesWithoutTheWindowsAndIsQueued() throws ReflectiveOperationException {
        input.move(100, 79);
        assertEquals(100, game.mouseX());
        assertEquals(400, game.mouseY()); // the window counts from its top
        assertTrue(game.mouseInside());
        assertEquals(5, window.x);
        MouseEvent moved = game.nextMouseEvent();
        assertEquals(new MouseEvent(0, false, 100, 400, 95, 394, 0, moved.timestampNs()), moved);
        assertNull(game.nextMouseEvent());
    }

    @Test
    void aClickIsAPressAndAReleaseWhereThePointerIsWithTheButtonHeldBetween() throws ReflectiveOperationException {
        input.move(100, 79);
        input.button(1, true);
        assertTrue(game.mouseButtonDown(3)); // LWJGL 2's right button
        assertFalse(game.mouseButtonDown(1));
        assertEquals(2, game.queuedMouseEvents());
        game.nextMouseEvent();
        MouseEvent press = game.nextMouseEvent();
        assertEquals(new MouseEvent(3, true, 100, 400, 0, 0, 0, press.timestampNs()), press);
        assertTrue(input.taken());
        input.button(1, false);
        assertFalse(input.taken());
        assertFalse(game.mouseButtonDown(3));
        MouseEvent release = game.nextMouseEvent();
        assertEquals(new MouseEvent(3, false, 100, 400, 0, 0, 0, release.timestampNs()), release);
    }

    @Test
    void aKeyIsHeldUntilItComesUpAndACharacterAloneHoldsNone() throws ReflectiveOperationException {
        input.key(21, 'r', true);
        assertTrue(game.keyDown(21));
        KeyEvent press = game.nextKeyEvent();
        assertEquals(new KeyEvent(21, 0, true, false, 'r', press.timestampNs(), 0), press);
        input.key(21, (char) 0, false);
        assertFalse(game.keyDown(21));
        assertFalse(game.nextKeyEvent().pressed());
        input.key(0, 'ö', true);
        assertFalse(game.keyDown(0));
        assertEquals('ö', game.nextKeyEvent().character());
        assertTrue(input.taken());
    }

    @Test
    void theWindowsOwnInputStillArrivesAndItsPointerTakesOver() throws ReflectiveOperationException {
        MouseEvent own = new MouseEvent(1, true, 5, 6, 0, 0, 0, 1);
        window.mouse.add(own);
        input.move(100, 79);
        game.nextMouseEvent();
        assertSame(own, game.nextMouseEvent());
        window.x = 7;
        assertEquals(7, game.mouseX());
        assertEquals(6, game.mouseY());
        assertFalse(game.mouseInside());
    }

    @Test
    void aPointerTheGamePlacesReplacesTheOnePutIn() throws ReflectiveOperationException {
        input.move(100, 79);
        game.mousePosition(5, 6); // where the window's pointer already is
        assertEquals(5, game.mouseX());
    }

    @Test
    void aFailureOfTheWindowsReachesTheGameAsItWas() {
        assertEquals("lost", assertThrows(IllegalStateException.class, game::swapBuffers).getMessage());
    }

    @Test
    void whileARequestIsGoingTheWindowsPointerDoesNotTakeOverAndItsEventsWait() throws ReflectiveOperationException {
        input.begin(() -> null);
        input.move(100, 79);
        MouseEvent own = new MouseEvent(1, true, 9, 9, 4, 3, 0, 1);
        window.mouse.add(own);
        window.x = 9; // the person's mouse moves between the move and the press
        window.y = 9;
        assertEquals(1, game.queuedMouseEvents());
        game.nextMouseEvent();
        assertNull(game.nextMouseEvent());
        assertEquals(100, game.mouseX());
        assertEquals(400, game.mouseY());
        assertTrue(game.mouseInside());
        input.button(0, true);
        MouseEvent press = game.nextMouseEvent();
        assertEquals(100, press.x());
        assertEquals(400, press.y());
        input.button(0, false);
        game.nextMouseEvent();

        input.end();
        assertEquals(1, game.queuedMouseEvents());
        assertSame(own, game.nextMouseEvent());
        assertEquals(100, game.mouseX()); // until the person moves again
        window.x = 10;
        assertEquals(10, game.mouseX());
        assertEquals(9, game.mouseY());
    }

    @Test
    void aPointerThePersonTookBackIsNotHeldForTheNextRequest() throws ReflectiveOperationException {
        input.begin(() -> null);
        input.move(100, 79);
        game.nextMouseEvent();
        input.end();
        window.x = 7;
        input.begin(() -> null);
        assertEquals(7, game.mouseX());
    }

    @Test
    void onlyInputIsLocked() throws Exception {
        synchronized (input) {
            Thread other = new Thread(() -> game.height());
            other.start();
            other.join(5000);
            assertFalse(other.isAlive());
        }
    }
}
