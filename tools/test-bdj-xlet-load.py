#!/usr/bin/env python3
"""Run with the built libbluray-j2se JAR and JDK 8 on PATH."""
from pathlib import Path
import subprocess
import sys
import tempfile

# Run the real entry-class loading path with two independent Xlet loaders.
# The patcher holds the first lookup open while the other tries to enter.
host = r"""
package org.videolan;

import java.io.File;
import java.lang.management.*;
import java.lang.reflect.Constructor;
import java.net.URL;
import java.util.concurrent.*;
import java.util.concurrent.atomic.AtomicInteger;

public class LoadTest {
    static final CountDownLatch first = new CountDownLatch(1);
    static final CountDownLatch release = new CountDownLatch(1);
    static final AtomicInteger loads = new AtomicInteger();
    public static final CyclicBarrier constructors = new CyclicBarrier(2);

    static BDJClassLoader loader() throws Exception {
        Constructor<BDJClassLoader> ctor = BDJClassLoader.class.getDeclaredConstructor(
                URL[].class, String.class, BDJClassFilePatcher.class);
        ctor.setAccessible(true);
        BDJClassFilePatcher probe = bytes -> {
            if (loads.incrementAndGet() == 1) {
                first.countDown();
                try { release.await(); }
                catch (InterruptedException e) { throw new AssertionError(e); }
            }
            return bytes;
        };
        return ctor.newInstance(new URL[]{new File("disc").toURI().toURL()}, "Entry", probe);
    }

    public static void main(String[] args) throws Exception {
        // libbluray normally redirects Java output to a native logger.
        java.io.PrintStream err = System.err;
        Class.forName("org.videolan.Logger");
        System.setErr(err);
        FutureTask<Object> a = new FutureTask<>(loader()::loadXlet);
        FutureTask<Object> b = new FutureTask<>(loader()::loadXlet);
        Thread other = new Thread(b);
        Thread initial = new Thread(a);
        initial.start();
        first.await();
        other.start();
        try {
            ThreadMXBean threads = ManagementFactory.getThreadMXBean();
            while (loads.get() == 1 && !b.isDone()) {
                ThreadInfo info = threads.getThreadInfo(other.getId());
                if (info != null && info.getThreadState() == Thread.State.BLOCKED &&
                        info.getLockOwnerId() == initial.getId())
                    break;
                Thread.yield();
            }
            if (loads.get() != 1 || b.isDone())
                throw new AssertionError("entry lookups overlapped");
        } finally {
            release.countDown();
        }
        if (a.get().getClass() == b.get().getClass() || loads.get() != 2)
            throw new AssertionError("loaders did not independently define the entry");
    }
}
"""

disc = r"""
import javax.tv.xlet.*;
import java.util.concurrent.TimeUnit;
public class Entry implements Xlet {
    public Entry() throws Exception {
        org.videolan.LoadTest.constructors.await(3, TimeUnit.SECONDS);
    }
    public void initXlet(XletContext context) {}
    public void startXlet() {}
    public void pauseXlet() {}
    public void destroyXlet(boolean force) {}
}
"""

jar = Path(sys.argv[1]).resolve(strict=True)
with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    (root / 'LoadTest.java').write_text(host)
    (root / 'Entry.java').write_text(disc)
    subprocess.run(['javac', '-cp', jar, '-d', '.', 'LoadTest.java', 'Entry.java'], cwd=root, check=True)
    (root / 'disc').mkdir()
    (root / 'Entry.class').rename(root / 'disc/Entry.class')
    subprocess.run(['java', '-cp', f'.:{jar}', 'org.videolan.LoadTest'], cwd=root, check=True, timeout=10)
    print('PASS independent class loaders, serialized entry lookup and concurrent constructors')
