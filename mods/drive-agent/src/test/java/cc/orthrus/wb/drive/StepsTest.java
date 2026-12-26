package cc.orthrus.wb.drive;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertSame;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

import java.util.ArrayList;
import java.util.List;

import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;

/** Steps with a clock, a screen and a game of the test's own. */
class StepsTest {
    private static final int KEY = 21;

    private final WindowInputTest.Window window = new WindowInputTest.Window();
    private final List<String> got = new ArrayList<>(); // what reached the game, and on which screen
    private long now = Long.MAX_VALUE - 5; // System.nanoTime may pass its largest value
    private Object screen = "oven";
    private Runnable onPress = () -> {};
    private WindowInputTest.Bridge game;
    private WindowInput input;
    private Steps steps;

    @BeforeEach
    void stand() throws ReflectiveOperationException {
        game = (WindowInputTest.Bridge) WindowInput.before(window, WindowInputTest.Bridge.class);
        input = WindowInput.of(game);
        steps = new Steps(() -> now, () -> screen);
    }

    private void click() {
        steps.start(input, List.of(on -> on.move(100, 79), on -> on.button(0, true), on -> on.button(0, false)));
    }

    private void press() {
        steps.start(input, List.of(on -> on.key(KEY, 'e', true), on -> on.key(KEY, (char) 0, false)));
    }

    /** The game empties its queues, as it does at the start of a tick. */
    private void take() {
        for (WindowInputTest.MouseEvent event; (event = game.nextMouseEvent()) != null; ) {
            got.add((event.button() == 0 ? "move" : event.pressed() ? "down" : "up") + " " + screen);
            if (event.pressed()) {
                onPress.run();
            }
        }
        for (WindowInputTest.KeyEvent event; (event = game.nextKeyEvent()) != null; ) {
            got.add((event.pressed() ? "key " + event.character() : "key up") + " " + screen);
            if (event.pressed()) {
                onPress.run();
            }
        }
    }

    /** Ticks and frames until the request is through. */
    private void play() {
        for (int tick = 0; steps.going(); tick++) {
            assertTrue(tick < 50, "still going");
            take();
            steps.frame();
        }
    }

    private String refusal() {
        return assertThrows(IllegalStateException.class, this::play).getMessage();
    }

    private void assertNothingLeft() {
        assertFalse(steps.going());
        assertFalse(game.mouseButtonDown(1));
        assertFalse(game.keyDown(KEY));
        got.clear();
        take();
        steps.frame();
        assertFalse(steps.going());
        assertEquals(List.of(), got);
    }

    @Test
    void aClickMovesPressesAndReleases() {
        click();
        play();
        assertEquals(List.of("move oven", "down oven", "up oven"), got);
        assertNothingLeft();
    }

    @Test
    void aGameThatNeverTakesTheInputEndsTheRequestAtTheDeadline() {
        click();
        assertTrue(steps.going());
        now += Steps.LIMIT - 1;
        steps.frame();
        assertTrue(steps.going());
        now++;
        assertTrue(assertThrows(IllegalStateException.class, steps::going).getMessage().contains("within 10 s"));
        assertNothingLeft();
        click(); // and the next request is served
        play();
        assertEquals(List.of("move oven", "down oven", "up oven"), got);
    }

    @Test
    void aGameThatDrawsNoFrameEndsTheRequestAtTheDeadlineAndTheButtonComesUp() {
        click();
        steps.going();
        take();
        steps.going();
        steps.frame();
        steps.going(); // the press goes in
        take();
        assertTrue(steps.going());
        assertTrue(steps.going()); // no frame since
        assertTrue(game.mouseButtonDown(1));
        now += Steps.LIMIT;
        assertThrows(IllegalStateException.class, steps::going);
        assertFalse(game.mouseButtonDown(1));
        take();
        assertEquals(List.of("move oven", "down oven", "up oven"), got);
        assertNothingLeft();
    }

    @Test
    void aReleaseTheGameHasNotTakenOutlastsTheNextRequestToo() {
        press();
        steps.going();
        take();
        now += Steps.LIMIT;
        assertThrows(IllegalStateException.class, steps::going);
        press();
        steps.going();
        now += Steps.LIMIT;
        assertThrows(IllegalStateException.class, steps::going);
        take();
        assertEquals(List.of("key e oven", "key up oven"), got);
        assertNothingLeft();
    }

    @Test
    void aPressTheGameComesToAfterTheDeadlineIsNotHandedOut() {
        press();
        steps.going();
        now += Steps.LIMIT; // the game stood still, and empties its queue before the agent's tick
        take();
        assertEquals(List.of(), got);
        assertTrue(refusal().contains("within 10 s"));
        assertNothingLeft();
    }

    @Test
    void aClickDoesNotPressOnAScreenThatOpenedAfterItsMove() {
        click();
        steps.going();
        take();
        steps.going();
        steps.frame();
        screen = null;
        assertEquals("the screen changed before the input was through: java.lang.String was open, now no screen",
                refusal());
        assertEquals(List.of("move oven"), got);
        assertNothingLeft();
    }

    @Test
    void aScreenThatChangesBetweenThePressGoingInAndTheGameTakingItGetsNoPress() {
        press();
        steps.going();
        screen = null;
        take();
        assertEquals(List.of(), got);
        assertFalse(game.keyDown(KEY));
        assertTrue(refusal().contains("the screen changed"));
        assertNothingLeft();
    }

    @Test
    void aKeyOrClickThatChangesTheScreenItselfSucceeds() {
        onPress = () -> screen = null;
        press();
        play();
        assertEquals(List.of("key e oven", "key up null"), got);
        got.clear();
        onPress = () -> screen = "inventory";
        press(); // with no screen open
        play();
        assertEquals(List.of("key e null", "key up inventory"), got);
        got.clear();
        onPress = () -> screen = "recipes";
        click();
        play();
        assertEquals(List.of("move inventory", "down inventory", "up recipes"), got);
        assertNothingLeft();
    }

    @Test
    void textStopsAtTheCharacterThatChangesTheScreen() {
        onPress = () -> screen = null;
        steps.start(input, List.of(on -> {
            for (char character : "eww".toCharArray()) {
                on.key(0, character, true);
            }
        }));
        assertTrue(refusal().contains("the screen changed"));
        assertEquals(List.of("key e oven"), got);
        assertNothingLeft();
    }

    @Test
    void anyFailureClearsTheRequestAndReleasesWhatIsDown() {
        for (Throwable failure : List.of(new IllegalArgumentException("odd"), new NoSuchMethodException("gone"),
                new AssertionError("broken"))) {
            got.clear();
            steps.start(input, List.of(on -> on.button(0, true), on -> fail(failure), on -> on.key(KEY, 'e', true)));
            Throwable thrown = assertThrows(Throwable.class, this::play);
            assertSame(failure, failure instanceof ReflectiveOperationException ? thrown.getCause() : thrown);
            assertFalse(game.mouseButtonDown(1));
            take();
            assertEquals(List.of("down oven", "up oven"), got);
            assertNothingLeft();
        }
        assertNull(input.refused());
    }

    private static void fail(Throwable failure) throws ReflectiveOperationException {
        if (failure instanceof ReflectiveOperationException reflective) {
            throw reflective;
        } else if (failure instanceof Error error) {
            throw error;
        }
        throw (RuntimeException) failure;
    }
}
