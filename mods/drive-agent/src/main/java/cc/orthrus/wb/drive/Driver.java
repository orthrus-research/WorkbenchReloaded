package cc.orthrus.wb.drive;

import com.google.gson.Gson;
import com.google.gson.JsonElement;
import com.google.gson.JsonObject;
import com.google.gson.JsonParser;

import java.io.File;
import java.io.IOException;
import java.lang.reflect.Method;
import java.nio.charset.StandardCharsets;
import java.nio.file.DirectoryStream;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.Paths;
import java.nio.file.StandardCopyOption;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.Iterator;
import java.util.List;
import java.util.Map;

import net.minecraft.client.Minecraft;
import net.minecraft.client.gui.GuiScreen;
import net.minecraft.client.settings.KeyBinding;
import net.minecraftforge.fml.common.Mod;
import net.minecraftforge.fml.common.ObfuscationReflectionHelper;
import net.minecraftforge.fml.common.eventhandler.SubscribeEvent;
import net.minecraftforge.fml.common.gameevent.TickEvent;
import net.minecraftforge.fml.relauncher.Side;

/**
 * Requests a session writes to an inbox, answered on the game's own thread. A request is a JSON file {@code
 * <id>.json} in {@code wb.driver.inbox} (default {@code <game>/wb-inbox}; write it under another name and rename it
 * in); the answer is {@code <id>.json} in {@code wb.driver.outbox} (default {@code <game>/wb-outbox}): {@code {"id",
 * "ok": true, "result"}} or {@code {"id", "ok": false, "error"}}. Requests are read every few ticks, in name order.
 *
 * <ul>
 *   <li>{@code {"action": "status"}}: the screen and its size, whether a world is loaded, the player's place, fps, heap
 *   <li>{@code {"action": "screenshot", "name": "a.png"}}: the current frame, as Capture saves them
 *   <li>{@code {"action": "chat", "text": "/time set day"}}: a chat line or command from the player
 *   <li>{@code {"action": "key", "name": "key.jump", "ticks": 5}}: holds a key binding through the game's input
 *   <li>{@code {"action": "move", "x": 100, "y": 80}}: the pointer to a point of the open screen, in its coordinates
 *   <li>{@code {"action": "click", "x": 100, "y": 80, "button": 0}}: the pointer there, then the button down and up
 *   <li>{@code {"action": "press", "key": "R"}}: a key down and up, by its LWJGL name; the open screen gets it
 *   <li>{@code {"action": "type", "text": "oven"}}: characters into the open screen
 *   <li>{@code {"action": "close"}}: closes the open screen
 *   <li>{@code {"action": "quit"}}: stops the game
 *   <li>{@code {"action": "route", "file": "<absolute path>", "name": "01-flight"}}: flies a wb/route/v1 route
 *   ({@link Route}); {@code route-status} says how far it has come, {@code route-stop} stops it
 * </ul>
 *
 * <p>move, click, press and type go in at the game's window ({@link Input}) and are answered once the game has taken
 * them and drawn a frame, with the screen open then as {@code after}; requests behind them wait.
 */
@Mod.EventBusSubscriber(modid = DriveAgent.ID, value = Side.CLIENT)
public final class Driver {
    static final boolean ON = Boolean.getBoolean("wb.driver");
    private static final int EVERY = 5;
    private static final Gson GSON = new Gson();
    private static final Map<KeyBinding, Integer> HELD = new HashMap<>();
    private static Method mouseClicked;
    private static Path inbox, outbox;
    private static long ticks;
    private static Path acting; // the request whose input is still going, and its answer
    private static JsonObject actingReply;

    private Driver() {}

    @SubscribeEvent
    public static void tick(TickEvent.ClientTickEvent event) {
        if (!ON || event.phase != TickEvent.Phase.END) {
            return;
        }
        ticks++;
        release();
        Minecraft mc = Minecraft.getMinecraft();
        try {
            if (acting != null && !acted(mc) || ticks % EVERY != 0) {
                return;
            }
            if (inbox == null) {
                inbox = folder("wb.driver.inbox", new File(mc.gameDir, "wb-inbox"));
                outbox = folder("wb.driver.outbox", new File(mc.gameDir, "wb-outbox"));
                DriveAgent.LOG.info("WB DRIVE inbox {} outbox {}", inbox, outbox);
            }
            for (Path request : pending()) {
                answer(mc, request);
                if (acting != null) {
                    break;
                }
            }
        } catch (IOException error) {
            DriveAgent.LOG.error("WB DRIVE cannot read its inbox: {}", error.toString());
        }
    }

    @SubscribeEvent
    public static void frame(TickEvent.RenderTickEvent event) {
        if (ON && event.phase == TickEvent.Phase.END) {
            Input.frame();
        }
    }

    /** Goes on with the input a request asked for; whether it is done and answered. */
    private static boolean acted(Minecraft mc) throws IOException {
        try {
            if (Input.going()) {
                return false;
            }
            actingReply.getAsJsonObject("result").addProperty("after", screen(mc));
        } catch (RuntimeException failure) {
            fail(actingReply, failure);
        }
        Path request = acting;
        acting = null;
        write(request, actingReply);
        return true;
    }

    private static Path folder(String property, File fallback) throws IOException {
        String given = System.getProperty(property);
        Path path = given != null ? Paths.get(given) : fallback.toPath();
        Files.createDirectories(path);
        return path;
    }

    private static List<Path> pending() throws IOException {
        List<Path> found = new ArrayList<>();
        try (DirectoryStream<Path> stream = Files.newDirectoryStream(inbox, "*.json")) {
            for (Path path : stream) {
                found.add(path);
            }
        }
        found.sort(null);
        return found;
    }

    private static void answer(Minecraft mc, Path request) throws IOException {
        String file = request.getFileName().toString();
        String id = file.substring(0, file.length() - ".json".length());
        JsonObject reply = new JsonObject();
        reply.addProperty("id", id);
        try {
            JsonObject body = JsonParser.parseString(new String(Files.readAllBytes(request), StandardCharsets.UTF_8))
                    .getAsJsonObject();
            reply.add("result", handle(mc, body));
            reply.addProperty("ok", true);
            if (Input.going()) {
                acting = request;
                actingReply = reply;
                return;
            }
        } catch (RuntimeException failure) {
            fail(reply, failure);
        }
        write(request, reply);
    }

    private static void fail(JsonObject reply, RuntimeException failure) {
        reply.remove("result");
        reply.addProperty("ok", false);
        reply.addProperty("error", failure.getClass().getSimpleName() + ": " + failure.getMessage());
    }

    private static void write(Path request, JsonObject reply) throws IOException {
        String id = reply.get("id").getAsString();
        Path part = outbox.resolve(id + ".json.part");
        Files.write(part, GSON.toJson(reply).getBytes(StandardCharsets.UTF_8));
        Files.move(part, outbox.resolve(id + ".json"), StandardCopyOption.REPLACE_EXISTING,
                StandardCopyOption.ATOMIC_MOVE);
        Files.deleteIfExists(request);
        DriveAgent.LOG.info("WB DRIVE answered {} ok={}", id, reply.get("ok").getAsBoolean());
    }

    private static JsonElement handle(Minecraft mc, JsonObject body) {
        String action = text(body, "action", null);
        if (action == null) {
            throw new IllegalArgumentException("a request names its action");
        }
        JsonObject result = new JsonObject();
        switch (action) {
            case "status":
                Runtime runtime = Runtime.getRuntime();
                result.addProperty("screen", screen(mc));
                if (mc.currentScreen != null) {
                    result.addProperty("width", mc.currentScreen.width);
                    result.addProperty("height", mc.currentScreen.height);
                }
                result.addProperty("world", mc.world != null);
                result.addProperty("fps", Minecraft.getDebugFPS());
                result.addProperty("heap_mb", (runtime.totalMemory() - runtime.freeMemory()) >> 20);
                result.addProperty("ticks", ticks);
                if (mc.player != null) {
                    JsonObject player = new JsonObject();
                    player.addProperty("x", mc.player.posX);
                    player.addProperty("y", mc.player.posY);
                    player.addProperty("z", mc.player.posZ);
                    player.addProperty("yaw", mc.player.rotationYaw);
                    player.addProperty("pitch", mc.player.rotationPitch);
                    result.add("player", player);
                }
                return result;
            case "screenshot":
                String name = text(body, "name", "wb-shot-" + System.currentTimeMillis() + ".png");
                if (!name.matches("[A-Za-z0-9._-]{1,100}\\.png")) {
                    throw new IllegalArgumentException("a screenshot name is letters, digits and . _ - ending .png");
                }
                result.addProperty("path", Capture.save(mc, name).getAbsolutePath());
                return result;
            case "chat":
                if (mc.player == null) {
                    throw new IllegalStateException("chat needs a world");
                }
                mc.player.sendChatMessage(text(body, "text", ""));
                return result;
            case "key":
                KeyBinding binding = binding(mc, text(body, "name", ""));
                int hold = body.has("ticks") ? Math.max(1, body.get("ticks").getAsInt()) : 1;
                KeyBinding.setKeyBindState(binding.getKeyCode(), true);
                KeyBinding.onTick(binding.getKeyCode());
                HELD.put(binding, hold);
                result.addProperty("held_ticks", hold);
                return result;
            case "move":
                result.addProperty("screen", screen(mc));
                Input.move(mc, body);
                return result;
            case "click":
                result.addProperty("screen", screen(mc));
                if (Input.available()) {
                    Input.click(mc, body);
                } else {
                    direct(mc.currentScreen, body);
                    result.addProperty("direct", true);
                }
                return result;
            case "press":
                result.addProperty("screen", screen(mc));
                Input.press(text(body, "key", ""));
                return result;
            case "type":
                if (mc.currentScreen == null) {
                    throw new IllegalStateException("no screen is open");
                }
                result.addProperty("screen", screen(mc));
                Input.type(text(body, "text", ""));
                return result;
            case "close":
                mc.displayGuiScreen(null);
                return result;
            case "quit":
                mc.shutdown();
                return result;
            case "route":
                return Route.start(mc, body);
            case "route-status":
                return Route.status();
            case "route-stop":
                return Route.stop("asked to stop");
            default:
                throw new IllegalArgumentException("no action " + action
                        + " (status, screenshot, chat, key, move, click, press, type, close, quit, route, route-status,"
                        + " route-stop)");
        }
    }

    private static String text(JsonObject body, String key, String fallback) {
        return body.has(key) && !body.get(key).isJsonNull() ? body.get(key).getAsString() : fallback;
    }

    private static KeyBinding binding(Minecraft mc, String name) {
        for (KeyBinding binding : mc.gameSettings.keyBindings) {
            if (binding.getKeyDescription().equals(name)) {
                return binding;
            }
        }
        throw new IllegalArgumentException("no key binding " + name + " (key.jump, key.forward, ...)");
    }

    private static void release() {
        for (Iterator<Map.Entry<KeyBinding, Integer>> it = HELD.entrySet().iterator(); it.hasNext(); ) {
            Map.Entry<KeyBinding, Integer> held = it.next();
            if (held.getValue() <= 1) {
                KeyBinding.setKeyBindState(held.getKey().getKeyCode(), false);
                it.remove();
            } else {
                held.setValue(held.getValue() - 1);
            }
        }
    }

    private static String screen(Minecraft mc) {
        return mc.currentScreen == null ? null : mc.currentScreen.getClass().getName();
    }

    /** A click where input cannot go in at the window: the screen's own handler, which no Forge event announces. */
    private static void direct(GuiScreen screen, JsonObject body) {
        if (screen == null) {
            throw new IllegalStateException("no screen is open");
        }
        try {
            if (mouseClicked == null) { // GuiScreen.mouseClicked, by its SRG name: the same in development and play
                mouseClicked = ObfuscationReflectionHelper.findMethod(
                        GuiScreen.class, "func_73864_a", void.class, int.class, int.class, int.class);
            }
            mouseClicked.invoke(screen, body.get("x").getAsInt(), body.get("y").getAsInt(),
                    body.has("button") ? body.get("button").getAsInt() : 0);
        } catch (ReflectiveOperationException failure) {
            throw new IllegalStateException("cannot click: " + failure, failure);
        }
    }
}
