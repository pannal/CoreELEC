#!/usr/bin/env python3
"""Check paused BD-J playlist clocks with the built libbluray JAR and JDK 8."""
from pathlib import Path
import os
import subprocess
import sys
import tempfile

# Run the actual playlist handler with a deterministic time base. libbluray
# redirects System.err to its native logger, so use the original descriptor.
source = r"""
import javax.media.Time;
import javax.media.TimeBase;
import org.videolan.media.content.playlist.Handler;

public class ClockTest extends Handler {
    long now;
    public TimeBase getTimeBase() {
        return new TimeBase() {
            public Time getTime() { return new Time(now); }
            public long getNanoseconds() { return now; }
        };
    }

    void check(long expected) {
        if (getMediaTime().getNanoseconds() != expected ||
            getMediaNanoseconds() != expected ||
            getSyncTime().getNanoseconds() != expected)
            throw new AssertionError("Inconsistent clocks at " + now);
    }

    void test() {
        state = Started;
        baseTime = 0;
        now = 1000000000L;
        check(now);
        doRateChanged(0.0f);
        now += 2000000000L;
        check(1000000000L);
        doRateChanged(1.0f);
        now += 1000000000L;
        check(2000000000L);
    }

    public static void main(String[] args) throws Exception {
        java.io.PrintStream err = new java.io.PrintStream(new java.io.FileOutputStream(java.io.FileDescriptor.err));
        try {
            new ClockTest().test();
        } catch (Throwable t) {
            t.printStackTrace(err);
            System.exit(1);
        }
        System.exit(0);
    }
}
"""

if __name__ == "__main__":
    jar = Path(sys.argv[1]).resolve(strict=True)
    with tempfile.TemporaryDirectory() as work:
        path = Path(work) / "ClockTest.java"
        path.write_text(source)
        subprocess.run(["javac", "-cp", jar, path], check=True)
        subprocess.run(["java", "-cp", os.pathsep.join([work, str(jar)]), "ClockTest"],
                       timeout=20, check=True)
    print("BD-J pause and resume clocks: PASS")
