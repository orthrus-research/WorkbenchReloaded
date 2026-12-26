package cc.orthrus.wb.drive;

import com.google.gson.JsonObject;

import java.util.List;

import net.minecraft.client.Minecraft;
import net.minecraft.client.gui.GuiScreen;

/**
 * The requests that act as a person at the mouse and keyboard, each a few {@link Steps} through {@link WindowInput}:
 * the pointer moves, a frame is drawn (screens learn what is under the pointer as they draw), the button or key goes
 * down, the game takes it, a frame is drawn, it comes up.
 */
final class Input {
    private static final String LAYER = "com.cleanroommc.lwjgly.";
    private static final int BUTTONS = 8;
    private static final Steps STEPS = new Steps(System::nanoTime, () -> Minecraft.getMinecraft().currentScreen);

    private Input() {}

    /** Whether this Cleanroom reads its input from a window bridge (0.7 does); without one there is no way in. */
    static boolean available() {
        try {
            named(LAYER + "LWJGLY");
            return true;
        } catch (ClassNotFoundException none) {
            return false;
        }
    }

    static void move(Minecraft mc, JsonObject body) {
        STEPS.start(window(), List.of(pointer(mc, body)));
    }

    static void click(Minecraft mc, JsonObject body) {
        int button = body.has("button") ? body.get("button").getAsInt() : 0;
        if (button < 0 || button >= BUTTONS) {
            throw new IllegalArgumentException("a button is 0 (left), 1 (right), 2 (middle) up to " + (BUTTONS - 1));
        }
        STEPS.start(window(), List.of(pointer(mc, body),
                window -> window.button(button, true), window -> window.button(button, false)));
    }

    static void press(String name) {
        WindowInput window = window();
        int code = scancode(name);
        if (code == 0) {
            throw new IllegalArgumentException("no key " + name + " (R, U, ESCAPE, RETURN, LSHIFT, F3, ...)");
        }
        // The character the key types on its own; type sends any other.
        char character = name.equals("SPACE") ? ' '
                : name.length() == 1 ? Character.toLowerCase(name.charAt(0)) : 0;
        STEPS.start(window, List.of(on -> on.key(code, character, true), on -> on.key(code, (char) 0, false)));
    }

    static void type(String text) {
        STEPS.start(window(), List.of(window -> {
            for (char character : text.toCharArray()) {
                window.key(0, character, true);
            }
        }));
    }

    static void frame() {
        STEPS.frame();
    }

    /** Whether a request's input is still going; takes its next step if the game is ready for it. */
    static boolean going() {
        return STEPS.going();
    }

    private static Steps.Step pointer(Minecraft mc, JsonObject body) {
        GuiScreen screen = mc.currentScreen;
        if (screen == null) {
            throw new IllegalStateException("no screen is open");
        }
        int x = body.get("x").getAsInt(), y = body.get("y").getAsInt();
        if (x < 0 || y < 0 || x >= screen.width || y >= screen.height) {
            throw new IllegalArgumentException(
                    x + ", " + y + " is outside the screen, " + screen.width + " x " + screen.height);
        }
        int pixelX = WindowInput.pixel(x, screen.width, mc.displayWidth);
        int pixelY = WindowInput.pixel(screen.height - 1 - y, screen.height, mc.displayHeight);
        return window -> window.move(pixelX, pixelY);
    }

    /** Stands in front of the window's bridge, the first time and again if Cleanroom has set another since. */
    private static WindowInput window() {
        if (!available()) {
            throw new IllegalStateException("this Cleanroom has no window bridge to put input in at: it needs 0.7");
        }
        try {
            Class<?> layer = named(LAYER + "LWJGLY");
            Class<?> type = named(LAYER + "spi.WindowBridge");
            Object bridge = layer.getMethod("windowBridge").invoke(null);
            if (WindowInput.of(bridge) == null) {
                bridge = WindowInput.before(bridge, type);
                layer.getMethod("setWindowBridge", type).invoke(null, bridge);
            }
            return WindowInput.of(bridge);
        } catch (ReflectiveOperationException failure) {
            throw new IllegalStateException("cannot reach the game's input: " + failure, failure);
        }
    }

    /** The window's number for a key LWJGL 2 names, 0 when there is none. */
    private static int scancode(String name) {
        try {
            Object key = named("org.lwjgl.input.Keyboard").getMethod("getKeyIndex", String.class).invoke(null, name);
            return (int) named(LAYER + "rt.Scancodes").getMethod("toSdl", int.class).invoke(null, key);
        } catch (ReflectiveOperationException failure) {
            throw new IllegalStateException("cannot reach the game's input: " + failure, failure);
        }
    }

    /** A class of the game's LWJGL layer, which is not there to compile against, from the loader the game has it from. */
    private static Class<?> named(String name) throws ClassNotFoundException {
        return Class.forName(name, true, Minecraft.class.getClassLoader());
    }
}
