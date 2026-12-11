import org.apache.commons.codec.binary.Hex;

class Check {
    public static void main(String[] args) {
        if (!Hex.encodeHexString(new byte[]{42}).equals("2a")) {
            throw new AssertionError("Hex conversion failed");
        }
    }
}
