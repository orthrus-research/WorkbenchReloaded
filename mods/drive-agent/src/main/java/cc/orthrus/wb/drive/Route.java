package cc.orthrus.wb.drive;

import com.google.gson.JsonArray;
import com.google.gson.JsonElement;
import com.google.gson.JsonObject;
import com.google.gson.JsonParser;

import java.io.BufferedWriter;
import java.io.File;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.Paths;
import java.util.Locale;

import net.minecraft.client.Minecraft;
import net.minecraft.client.entity.EntityPlayerSP;
import net.minecraftforge.fml.common.Mod;
import net.minecraftforge.fml.common.eventhandler.SubscribeEvent;
import net.minecraftforge.fml.common.gameevent.TickEvent;
import net.minecraftforge.fml.relauncher.Side;

/**
 * Flies a camera route ({@code wb/route/v1}, as drive.path writes it). From the tick it starts, the player takes the
 * pose of frame {@code floor(tick * fps / 20)} at the end of every client tick, so the game moves it as it moves a
 * player: its position goes to the server with the next tick's movement packet, and its view is drawn between the
 * two ticks' poses. A route never cuts and never moves the player more than {@link #MAX_STEP} blocks in one tick,
 * since the server refuses a move over 10 blocks in one packet; lab.run checks the same before a session starts.
 *
 * <p>While it flies, every tick goes to a trace, {@code <game>/wb-route/<name>.csv}: the tick, the frame applied,
 * the milliseconds since the start, where the player stands, where it looks and the frame rate. Its marker lines:
 *
 * <pre>
 * WB ROUTE start &lt;name&gt; frames=.. fps=.. seconds=..
 * WB ROUTE done &lt;name&gt; poses=.. frames=.. planned=..s actual=..s ticks=..
 * WB ROUTE stopped &lt;name&gt;: &lt;why&gt;
 * </pre>
 *
 * <p>{@code planned} is how long the route is at its frame rate, {@code actual} how long the client took over it by
 * the clock: a client that falls behind its ticks flies the route slower than planned.
 */
@Mod.EventBusSubscriber(modid = DriveAgent.ID, value = Side.CLIENT)
public final class Route {
    static final double MAX_STEP = 8.0;
    private static final double TICKS = 20.0;
    private static final String FORMAT = "wb/route/v1";

    private static String name;
    private static double[][] poses; // x, y, z, yaw, pitch; null when no route flies
    private static double fps;
    private static long tick, started;
    private static int applied, last;
    private static BufferedWriter trace;

    private Route() {}

    /** Starts a route: {@code {"file": <absolute path>, "name": <letters, digits, - and _>}}. */
    static JsonObject start(Minecraft mc, JsonObject body) {
        if (poses != null) {
            throw new IllegalStateException("route " + name + " is still flying");
        }
        if (mc.player == null || mc.world == null) {
            throw new IllegalStateException("a route needs a world");
        }
        String given = body.has("name") ? body.get("name").getAsString() : "route";
        if (!given.matches("[A-Za-z0-9_-]{1,80}")) {
            throw new IllegalArgumentException("a route's name is letters, digits, - and _");
        }
        if (!body.has("file")) {
            throw new IllegalArgumentException("a route request names its file");
        }
        Path file = Paths.get(body.get("file").getAsString());
        JsonObject doc;
        try {
            doc = JsonParser.parseString(new String(Files.readAllBytes(file), StandardCharsets.UTF_8)).getAsJsonObject();
        } catch (IOException | RuntimeException failure) {
            throw new IllegalArgumentException("cannot read the route " + file + ": " + failure.getMessage(), failure);
        }
        if (!doc.has("format") || !FORMAT.equals(doc.get("format").getAsString())) {
            throw new IllegalArgumentException(file + " is not " + FORMAT);
        }
        double rate = doc.get("fps").getAsDouble();
        JsonArray list = doc.getAsJsonArray("poses");
        if (!(rate > 0) || list == null || list.size() == 0) {
            throw new IllegalArgumentException(file + " has no poses, or no frame rate");
        }
        double[][] read = new double[list.size()][];
        for (int i = 0; i < list.size(); i++) {
            JsonObject pose = list.get(i).getAsJsonObject();
            JsonElement phase = pose.get("phase");
            if (phase != null && "cut".equals(phase.getAsString())) {
                throw new IllegalArgumentException(file + " cuts at frame " + i + ": a flight cannot teleport");
            }
            read[i] = new double[] {
                pose.get("x").getAsDouble(), pose.get("y").getAsDouble(), pose.get("z").getAsDouble(),
                pose.get("yaw").getAsDouble(), pose.get("pitch").getAsDouble()};
        }
        double fastest = fastest(read, rate);
        if (fastest > MAX_STEP) {
            throw new IllegalArgumentException(String.format(Locale.ROOT,
                    "%s moves %.2f blocks in one tick; the server refuses moves over 10, a route keeps under %.0f",
                    file, fastest, MAX_STEP));
        }
        File folder = new File(mc.gameDir, "wb-route");
        try {
            Files.createDirectories(folder.toPath());
            trace = Files.newBufferedWriter(folder.toPath().resolve(given + ".csv"), StandardCharsets.UTF_8);
            trace.write("tick,frame,ms,x,y,z,yaw,pitch,fps\n");
        } catch (IOException failure) {
            throw new IllegalStateException("cannot write the route's trace: " + failure, failure);
        }
        name = given;
        poses = read;
        fps = rate;
        tick = 0;
        applied = 0;
        last = -1;
        started = System.nanoTime();
        double seconds = (read.length - 1) / rate;
        DriveAgent.LOG.info(String.format(Locale.ROOT, "WB ROUTE start %s frames=%d fps=%s seconds=%.3f",
                name, read.length, rate, seconds));
        JsonObject result = new JsonObject();
        result.addProperty("name", name);
        result.addProperty("frames", read.length);
        result.addProperty("fps", rate);
        result.addProperty("seconds", seconds);
        result.addProperty("max_step", fastest);
        return result;
    }

    /** Whether a route flies, and how far it has come. */
    static JsonObject status() {
        JsonObject result = new JsonObject();
        result.addProperty("flying", poses != null);
        if (poses != null) {
            result.addProperty("name", name);
            result.addProperty("frame", Math.max(last, 0));
            result.addProperty("frames", poses.length);
        }
        return result;
    }

    /** Stops the route that flies, if one does, where the player is. */
    static JsonObject stop(String why) {
        JsonObject result = status();
        if (poses != null) {
            DriveAgent.LOG.info("WB ROUTE stopped {}: {}", name, why);
            close();
        }
        return result;
    }

    /** The most the player moves in one tick, taking the pose of frame floor(tick * fps / 20) each tick. */
    static double fastest(double[][] read, double rate) {
        long ticks = (long) Math.ceil((read.length - 1) * TICKS / rate - 1e-9);
        double most = 0;
        double[] before = read[0];
        for (long t = 1; t <= ticks; t++) {
            double[] now = read[frameAt(t, rate, read.length)];
            double dx = now[0] - before[0], dy = now[1] - before[1], dz = now[2] - before[2];
            most = Math.max(most, Math.sqrt(dx * dx + dy * dy + dz * dz));
            before = now;
        }
        return most;
    }

    private static int frameAt(long t, double rate, int frames) {
        return (int) Math.min(frames - 1, (long) Math.floor(t * rate / TICKS + 1e-9));
    }

    @SubscribeEvent
    public static void tick(TickEvent.ClientTickEvent event) {
        if (poses == null || event.phase != TickEvent.Phase.END) {
            return;
        }
        Minecraft mc = Minecraft.getMinecraft();
        EntityPlayerSP player = mc.player;
        if (player == null || mc.world == null) {
            stop("the player left the world");
            return;
        }
        int frame = frameAt(tick, fps, poses.length);
        double[] pose = poses[frame];
        // Set at the end of the tick: the next tick starts from here, so the view is drawn from this pose to the next.
        player.setPosition(pose[0], pose[1], pose[2]);
        player.rotationYaw = (float) pose[3];
        player.rotationPitch = (float) pose[4];
        player.motionX = 0;
        player.motionY = 0;
        player.motionZ = 0;
        if (frame != last) {
            applied++;
            last = frame;
        }
        try {
            trace.write(String.format(Locale.ROOT, "%d,%d,%.1f,%.4f,%.4f,%.4f,%.2f,%.2f,%d\n", tick, frame,
                    (System.nanoTime() - started) / 1e6, player.posX, player.posY, player.posZ, pose[3], pose[4],
                    Minecraft.getDebugFPS()));
        } catch (IOException failure) {
            DriveAgent.LOG.error("WB ROUTE cannot write its trace: {}", failure.toString());
        }
        if (frame == poses.length - 1) {
            DriveAgent.LOG.info(String.format(Locale.ROOT,
                    "WB ROUTE done %s poses=%d frames=%d planned=%.3fs actual=%.3fs ticks=%d", name, applied,
                    poses.length, (poses.length - 1) / fps, (System.nanoTime() - started) / 1e9, tick));
            close();
            return;
        }
        tick++;
    }

    private static void close() {
        try {
            if (trace != null) {
                trace.close();
            }
        } catch (IOException failure) {
            DriveAgent.LOG.error("WB ROUTE cannot close its trace: {}", failure.toString());
        }
        trace = null;
        poses = null;
    }
}
