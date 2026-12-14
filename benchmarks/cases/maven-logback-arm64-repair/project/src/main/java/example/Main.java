package example;

import ch.qos.logback.classic.Level;
import ch.qos.logback.classic.Logger;
import ch.qos.logback.classic.LoggerContext;

public final class Main {
    public static void main(String[] args) {
        LoggerContext context = new LoggerContext();
        Logger root = context.getLogger("ROOT");
        root.setLevel(Level.OFF);
        context.stop();
        System.out.println("logback ready");
    }
}
