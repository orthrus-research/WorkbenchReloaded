package cc.orthrus.wb.drive;

import java.lang.reflect.Array;
import java.lang.reflect.InvocationHandler;
import java.lang.reflect.InvocationTargetException;
import java.lang.reflect.Method;
import java.lang.reflect.Proxy;
import java.lang.reflect.RecordComponent;
import java.util.ArrayDeque;
import java.util.Deque;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.function.Supplier;

/**
 * Mouse and key input put in at the game's window, where a person's arrives. Cleanroom's LWJGL 2 layer (LWJGLY) reads
 * {@code Mouse} and {@code Keyboard} from one object, its window bridge; this stands in front of that object, hands
 * out the events it was given before the window's own, and answers for the pointer and the held buttons and keys. The
 * game then takes the input off its queue itself, so every reader sees it as it sees a person's: the screen, Forge's
 * GUI input events and LWJGL's event and polled state.
 *
 * <p>The person's own pointer is never moved. The pointer put here holds until the window's own pointer moves or the
 * game places or grabs it. While a request's input is going ({@link #begin} to {@link #end} or {@link #stop}) the
 * window's own pointer does not take over, and its mouse events wait in a queue that drops the oldest past 1024.
 *
 * <p>The game reads its input on its own thread, but anything may ask whether a key is down (a tooltip built elsewhere
 * asks for shift), so what is kept here is locked. The window is only ever called outside that lock: swapping
 * buffers, above all, holds up nobody.
 *
 * <p>The bridge's interface gains methods and event fields between LWJGLY releases and is absent before them, so it is
 * met by name: a proxy passes on what it does not know, and an event field without a value here is zero.
 */
final class WindowInput implements InvocationHandler {
    private final Object window;
    private final Class<?> mouseEvent, keyEvent;
    private final Method windowX, windowY, windowHeight;
    private final Lane mouse = new Lane();
    private final Lane keys = new Lane();
    private boolean placed, going;
    private float x, y, windowXThen, windowYThen;
    private Supplier<String> objection = () -> null;
    private String refused;

    /** An event for the game. {@code which} is the button or key it presses or releases, 0 for none. */
    private record Given(Object event, int which, boolean pressed) {
        /** A release always goes through; a move, a press or a character only where the request may still act. */
        boolean release() {
            return which != 0 && !pressed;
        }
    }

    /** The mouse's or the keyboard's events, and what is down: as the window says it, and as the game was told. */
    private static final class Lane {
        final Deque<Given> events = new ArrayDeque<>();
        final Set<Integer> down = new HashSet<>();
        final Set<Integer> told = new HashSet<>();

        void clear() {
            events.clear();
            down.clear();
        }
    }

    /** Where the pointer is, and whether it was put there. */
    private record Pointer(float x, float y, boolean put) {}

    private WindowInput(Object window, Class<?> type) throws ReflectiveOperationException {
        this.window = window;
        this.mouseEvent = type.getMethod("nextMouseEvent").getReturnType();
        this.keyEvent = type.getMethod("nextKeyEvent").getReturnType();
        this.windowX = type.getMethod("mouseX");
        this.windowY = type.getMethod("mouseY");
        this.windowHeight = type.getMethod("height");
    }

    /** What stands in front of a window bridge: {@code type} is the bridge's interface. */
    static Object before(Object window, Class<?> type) throws ReflectiveOperationException {
        return Proxy.newProxyInstance(type.getClassLoader(), new Class<?>[] {type}, new WindowInput(window, type));
    }

    /** The input standing in front of {@code bridge}, or null when it is the window's own. */
    static WindowInput of(Object bridge) {
        return bridge != null && Proxy.isProxyClass(bridge.getClass())
                && Proxy.getInvocationHandler(bridge) instanceof WindowInput input ? input : null;
    }

    /**
     * The pixel, along one axis, that the game turns into screen coordinate {@code at}: it computes
     * {@code pixel * scaled / pixels} in whole numbers, and this is the pixel at the middle of those that give it.
     */
    static int pixel(int at, int scaled, int pixels) {
        return (int) ((2L * at + 1) * pixels / (2L * scaled));
    }

    /**
     * A request's input begins. {@code objection} says why nothing more may go down, or null; it is asked as a press
     * comes in and again as the game takes it, since the screen can change between the two.
     */
    void begin(Supplier<String> objection) throws ReflectiveOperationException {
        pointer(); // one the person has taken back since is not held for this request
        synchronized (this) {
            this.objection = objection;
            refused = null;
            going = true;
        }
    }

    /** The request's input is through. The pointer stays until the window's own moves from where it is now. */
    void end() throws ReflectiveOperationException {
        float ownX = (float) windowX.invoke(window), ownY = (float) windowY.invoke(window);
        synchronized (this) {
            windowXThen = ownX;
            windowYThen = ownY;
            over();
        }
    }

    /**
     * The request's input ends here: what the game has not taken is dropped, the pointer is the window's again, and
     * what the game was told is down comes up, where it went down.
     */
    void stop() throws ReflectiveOperationException {
        float atX, atY;
        List<Integer> buttons, held;
        synchronized (this) {
            atX = x;
            atY = y;
            buttons = List.copyOf(mouse.told);
            held = List.copyOf(keys.told);
            mouse.clear();
            keys.clear();
            placed = false;
            over();
        }
        for (int button : buttons) {
            give(mouse, new Given(event(mouseEvent, Map.of("button", button, "x", atX, "y", atY)), button, false));
        }
        for (int key : held) {
            give(keys, new Given(event(keyEvent, Map.of("scancode", key)), key, false));
        }
    }

    private void over() {
        going = false;
        objection = () -> null;
        refused = null;
    }

    /** Why input of this request was refused, or null: from then on it takes none. */
    synchronized String refused() {
        return refused;
    }

    /** Moves the pointer to a pixel, counted from the window's bottom left as LWJGL 2 does. */
    void move(int pixelX, int pixelY) throws ReflectiveOperationException {
        float toX = pixelX;
        float toY = (int) windowHeight.invoke(window) - 1 - pixelY;
        Pointer from = pointer();
        float ownX = (float) windowX.invoke(window), ownY = (float) windowY.invoke(window);
        Object moved = event(mouseEvent, Map.of("x", toX, "y", toY, "dx", toX - from.x, "dy", toY - from.y));
        synchronized (this) {
            if (give(mouse, new Given(moved, 0, false))) {
                windowXThen = ownX;
                windowYThen = ownY;
                x = toX;
                y = toY;
                placed = true;
            }
        }
    }

    /** Presses or releases a button where the pointer is: 0 left, 1 right, 2 middle, as LWJGL 2 counts them. */
    void button(int button, boolean pressed) throws ReflectiveOperationException {
        int counted = button == 1 ? 3 : button == 2 ? 2 : button + 1; // the window counts left, middle, right from 1
        Pointer at = pointer();
        give(mouse, new Given(event(mouseEvent, Map.of("button", counted, "pressed", pressed, "x", at.x, "y", at.y)),
                counted, pressed));
    }

    /** Presses or releases a key by its scancode; a character alone, as an input method types it, has scancode 0. */
    void key(int scancode, char character, boolean pressed) throws ReflectiveOperationException {
        give(keys, new Given(event(keyEvent,
                Map.of("scancode", scancode, "character", character, "pressed", pressed)), scancode, pressed));
    }

    /** Whether the game has taken everything put in. */
    synchronized boolean taken() {
        return mouse.events.isEmpty() && keys.events.isEmpty();
    }

    @Override
    public Object invoke(Object proxy, Method method, Object[] args) throws Throwable {
        switch (method.getName()) {
            case "equals":
                return proxy == args[0];
            case "nextMouseEvent": {
                Object event = next(mouse);
                if (event != null || keepsOwn()) {
                    return event;
                }
                break;
            }
            case "nextKeyEvent": {
                Object event = next(keys);
                if (event != null) {
                    return event;
                }
                break;
            }
            case "queuedMouseEvents":
                return queued(mouse) + (keepsOwn() ? 0 : (int) pass(method, args));
            case "queuedKeyEvents":
                return queued(keys) + (int) pass(method, args);
            case "mouseButtonDown":
                if (down(mouse, args[0])) {
                    return true;
                }
                break;
            case "keyDown":
                if (down(keys, args[0])) {
                    return true;
                }
                break;
            case "mouseX":
                return pointer().x;
            case "mouseY":
                return pointer().y;
            case "mouseInside":
                if (pointer().put) {
                    return true;
                }
                break;
            case "mousePosition", "grabMouse":
                synchronized (this) {
                    placed = false;
                }
                break;
            default:
                break;
        }
        return pass(method, args);
    }

    /** Puts an event in, unless the request may not act any more; whether it did. */
    private synchronized boolean give(Lane lane, Given given) {
        if (!allowed(given)) {
            return false;
        }
        if (given.which != 0) {
            hold(lane.down, given);
        }
        lane.events.add(given);
        return true;
    }

    private synchronized Object next(Lane lane) {
        Given given = lane.events.peek();
        if (given == null || !allowed(given)) {
            return null;
        }
        if (given.which != 0) {
            hold(lane.told, given);
        }
        return lane.events.remove().event;
    }

    /** Whether an event may pass; the first that may not takes everything waiting with it. */
    private boolean allowed(Given given) {
        if (given.release()) {
            return true;
        }
        if (refused == null) {
            refused = objection.get();
            if (refused != null) {
                mouse.clear();
                keys.clear();
            }
        }
        return refused == null;
    }

    private synchronized int queued(Lane lane) {
        return lane.events.size();
    }

    private synchronized boolean down(Lane lane, Object which) {
        return lane.down.contains(which);
    }

    /** Whether the window's own mouse events wait: they would act, or drag, away from the pointer put here. */
    private synchronized boolean keepsOwn() {
        return going && placed;
    }

    private Pointer pointer() throws ReflectiveOperationException {
        float ownX = (float) windowX.invoke(window), ownY = (float) windowY.invoke(window);
        synchronized (this) {
            placed = placed && (going || ownX == windowXThen && ownY == windowYThen);
            return placed ? new Pointer(x, y, true) : new Pointer(ownX, ownY, false);
        }
    }

    private Object pass(Method method, Object[] args) throws Throwable {
        try {
            return method.invoke(window, args);
        } catch (InvocationTargetException failure) {
            throw failure.getCause();
        }
    }

    private static void hold(Set<Integer> down, Given given) {
        if (given.pressed) {
            down.add(given.which);
        } else {
            down.remove(given.which);
        }
    }

    private static Object event(Class<?> type, Map<String, Object> values) throws ReflectiveOperationException {
        RecordComponent[] fields = type.getRecordComponents();
        Class<?>[] types = new Class<?>[fields.length];
        Object[] given = new Object[fields.length];
        for (int i = 0; i < fields.length; i++) {
            types[i] = fields[i].getType();
            Object value = values.get(fields[i].getName());
            if (value == null && fields[i].getName().equals("timestampNs")) {
                value = System.nanoTime();
            }
            given[i] = value != null ? value : Array.get(Array.newInstance(types[i], 1), 0);
        }
        return type.getDeclaredConstructor(types).newInstance(given);
    }
}
