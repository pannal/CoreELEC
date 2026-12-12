// SPDX-License-Identifier: LGPL-2.1-or-later
// Run with Java 8 and both patched libbluray JARs on the class path.
import java.io.PrintStream;
import java.lang.reflect.Field;
import java.lang.reflect.InvocationTargetException;
import java.lang.reflect.Method;
import java.rmi.RemoteException;
import java.util.concurrent.CountDownLatch;

public class TestBdjIxc {
    private static volatile boolean interrupted;

    public static void main(String[] args) throws Exception {
        PrintStream out = System.out;
        PrintStream err = System.err;
        Field shutdown = Class.forName("org.videolan.Libbluray").getDeclaredField("shuttingDown");
        Method join = Class.forName("org.videolan.IxcRegistryImpl")
                .getDeclaredMethod("joinRemoteThread", Thread.class);
        // The BD-J logger redirects these to its native callback inside Kodi.
        System.setOut(out);
        System.setErr(err);
        shutdown.setAccessible(true);
        join.setAccessible(true);

        for (String scenario : new String[]{"playback", "closing", "in-flight", "unresponsive"}) {
            boolean playback = scenario.equals("playback");
            boolean stubborn = scenario.equals("unresponsive");
            CountDownLatch ready = new CountDownLatch(1);
            CountDownLatch release = new CountDownLatch(1);
            shutdown.setBoolean(null, scenario.equals("closing") || stubborn);
            interrupted = false;
            Thread remote = new Thread(() -> {
                ready.countDown();
                try {
                    Thread.sleep(playback ? 850 : 6000);
                } catch (InterruptedException e) {
                    interrupted = true;
                    if (stubborn) {
                        try {
                            release.await();
                        } catch (InterruptedException unexpected) {
                            throw new AssertionError(unexpected);
                        }
                    }
                }
            });
            remote.setDaemon(true);
            remote.start();
            ready.await();
            if (scenario.equals("in-flight")) {
                new Thread(() -> {
                    try {
                        Thread.sleep(200);
                        shutdown.setBoolean(null, true);
                    } catch (Exception e) {
                        throw new AssertionError(e);
                    }
                }).start();
            }
            long start = System.nanoTime();
            boolean timedOut = false;
            try {
                join.invoke(null, remote);
            } catch (InvocationTargetException e) {
                if (!(e.getCause() instanceof RemoteException))
                    throw e;
                timedOut = true;
            }
            long elapsed = (System.nanoTime() - start) / 1000000;
            if (timedOut != stubborn || remote.isAlive() != stubborn ||
                    interrupted == playback || elapsed > 3000)
                throw new AssertionError(scenario + " failed after " + elapsed + " ms");
            release.countDown();
            remote.join();
            out.println(scenario + " passed in " + elapsed + " ms");
        }
    }
}
