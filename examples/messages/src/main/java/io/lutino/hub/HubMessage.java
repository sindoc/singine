package io.lutino.hub;

import com.fasterxml.jackson.core.JsonParser;
import com.fasterxml.jackson.core.JsonProcessingException;
import com.fasterxml.jackson.core.type.TypeReference;
import com.fasterxml.jackson.databind.ObjectMapper;

import javax.net.ssl.KeyManagerFactory;
import javax.net.ssl.SSLContext;
import javax.net.ssl.TrustManagerFactory;
import java.io.ByteArrayInputStream;
import java.io.IOException;
import java.net.ProxySelector;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.nio.ByteBuffer;
import java.nio.charset.CharacterCodingException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.security.GeneralSecurityException;
import java.security.KeyStore;
import java.security.MessageDigest;
import java.security.PrivateKey;
import java.security.Signature;
import java.security.cert.CertPathValidator;
import java.security.cert.CertificateFactory;
import java.security.cert.PKIXParameters;
import java.security.cert.TrustAnchor;
import java.security.cert.X509Certificate;
import java.time.Instant;
import java.time.temporal.ChronoUnit;
import java.util.ArrayList;
import java.util.Base64;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.UUID;

/**
 * The Decision Hub message for the JVM: what singine/message.py does, for Camel and Mule.
 *
 * <p>Made from the folder that {@code singine cert issue NAME} prints. Thread-safe.
 */
public final class HubMessage {
    public static final String MEDIA_TYPE = "application/cloudevents+json";
    private static final String PARTY = "https://singine.local/party/";
    private static final String PROOF = "hub-message+jwt", WATERMARK = "hub-watermark+jwt";
    private static final Set<String> NOT_ATTRIBUTES = Set.of("data", "data_base64", "proof");
    private static final List<String> REQUIRED = List.of("specversion", "id", "source", "recipient", "type",
            "time", "subject", "datacontenttype", "watermark", "proof");
    private static final ObjectMapper JSON = new ObjectMapper().enable(JsonParser.Feature.STRICT_DUPLICATE_DETECTION);
    private static final TypeReference<Map<String, Object>> MAP = new TypeReference<>() { };
    private static final Base64.Encoder B64U = Base64.getUrlEncoder().withoutPadding();

    /** The message, or the request for one, is not acceptable. */
    public static final class Refused extends RuntimeException {
        public Refused(String why) {
            super(why);
        }
    }

    private final Path folder;
    private final String name;
    private final PrivateKey key;
    private final X509Certificate certificate, root;
    private final HttpClient http;

    public HubMessage(String partyFolder) throws GeneralSecurityException, IOException {
        folder = Path.of(partyFolder);
        char[] password = Files.readString(folder.resolve("password")).strip().toCharArray();
        KeyStore own = KeyStore.getInstance(folder.resolve("keystore.p12").toFile(), password);
        KeyStore trusted = KeyStore.getInstance(folder.resolve("truststore.p12").toFile(), password);
        name = own.aliases().nextElement();
        key = (PrivateKey) own.getKey(name, password);
        certificate = (X509Certificate) own.getCertificate(name);
        root = (X509Certificate) trusted.getCertificate(trusted.aliases().nextElement());

        KeyManagerFactory keys = KeyManagerFactory.getInstance(KeyManagerFactory.getDefaultAlgorithm());
        keys.init(own, password);
        TrustManagerFactory trust = TrustManagerFactory.getInstance(TrustManagerFactory.getDefaultAlgorithm());
        trust.init(trusted);
        SSLContext tls = SSLContext.getInstance("TLS");
        tls.init(keys.getKeyManagers(), trust.getTrustManagers(), null);
        http = HttpClient.newBuilder().sslContext(tls).proxy(ProxySelector.of(null)).build();
    }

    // ── receiving ────────────────────────────────────────────────────────────

    /**
     * Checks a message for this party. Returns its attributes, plus {@code payload} (byte[])
     * and {@code authority} (the watermark's claims).
     */
    public Map<String, Object> receive(String json) {
        Map<String, Object> message;
        try {
            message = JSON.readValue(json, MAP);
        } catch (JsonProcessingException e) {
            throw new Refused("The message is not valid JSON.");
        }
        Map<String, Object> event = new LinkedHashMap<>(message);
        event.keySet().removeAll(NOT_ATTRIBUTES);
        for (String attribute : REQUIRED) {
            if (!(message.get(attribute) instanceof String)) {
                throw new Refused("The message has no " + attribute + ".");
            }
        }
        if (!"1.0".equals(event.get("specversion"))) {
            throw new Refused("Only CloudEvents 1.0 is understood.");
        }
        if (!(PARTY + name).equals(event.get("recipient"))) {
            throw new Refused("This message is for " + event.get("recipient") + ".");
        }
        byte[] payload = payload(message);
        Signed proof = unsign(PROOF, (String) message.get("proof"));
        if (!(PARTY + proof.party).equals(event.get("source"))) {
            throw new Refused("The message was not signed by its source.");
        }
        if (!event.equals(proof.claims.get("event")) || !digest(payload).equals(proof.claims.get("digest"))) {
            throw new Refused("The message was changed after it was signed.");
        }
        Signed mark = unsign(WATERMARK, (String) message.get("watermark"));
        if (!mark.party.equals("singine")) {
            throw new Refused("The watermark was not issued by singine.");
        }
        for (String bound : List.of("id", "source", "subject")) {
            if (!event.get(bound).equals(mark.claims.get(bound))) {
                throw new Refused("The watermark belongs to another message.");
            }
        }
        if (!digest(payload).equals(mark.claims.get("digest"))) {
            throw new Refused("The watermark belongs to another message.");
        }
        event.put("payload", payload);
        event.put("authority", mark.claims);
        return event;
    }

    /** {@link #receive(String)} in one static call, for Mule's Java module. */
    public static Map<String, Object> receive(String folder, String json) throws GeneralSecurityException, IOException {
        return new HubMessage(folder).receive(json);
    }

    // ── sending ──────────────────────────────────────────────────────────────

    /** A signed message as JSON. singine, at {@code singineUrl}, is asked for the watermark and may refuse. */
    public String pack(String singineUrl, String to, String type, String topic, byte[] data, String mediaType,
                       String correlationId) throws GeneralSecurityException, IOException, InterruptedException {
        Map<String, Object> event = new LinkedHashMap<>();
        event.put("specversion", "1.0");
        event.put("id", UUID.randomUUID().toString());
        event.put("source", PARTY + name);
        event.put("recipient", PARTY + to);
        event.put("type", type);
        event.put("time", Instant.now().truncatedTo(ChronoUnit.SECONDS).toString());
        event.put("subject", topic);
        event.put("datacontenttype", mediaType);
        if (correlationId != null) {
            event.put("correlationid", correlationId);
        }
        Map<String, Object> answer = post(singineUrl + "/watermarks", "application/json",
                JSON.writeValueAsString(Map.of("event", event, "digest", digest(data))));
        event.put("watermark", answer.get("watermark"));
        String proof = sign(PROOF, Map.of("event", event, "digest", digest(data)));
        Map<String, Object> message = new LinkedHashMap<>(event);
        message.put("proof", proof);
        String text = isText(mediaType) ? utf8(data) : null;
        if (text != null) {
            message.put("data", text);
        } else {
            message.put("data_base64", Base64.getEncoder().encodeToString(data));
        }
        return JSON.writeValueAsString(message);
    }

    /** POST with this party's certificate; the JSON answer, or Refused with the reason. */
    public Map<String, Object> post(String url, String mediaType, String body) throws IOException, InterruptedException {
        HttpResponse<String> r = http.send(HttpRequest.newBuilder(URI.create(url)).header("Content-Type", mediaType)
                .POST(HttpRequest.BodyPublishers.ofString(body)).build(), HttpResponse.BodyHandlers.ofString());
        if (r.statusCode() >= 300) {
            throw new Refused(r.statusCode() + ": " + r.body());
        }
        return JSON.readValue(r.body(), MAP);
    }

    // ── payload ──────────────────────────────────────────────────────────────

    private static byte[] payload(Map<String, Object> message) {
        Object text = message.get("data"), base64 = message.get("data_base64");
        if (message.containsKey("data") == message.containsKey("data_base64")) {
            throw new Refused("A message needs exactly one of data and data_base64.");
        }
        try {
            return text != null ? ((String) text).getBytes(StandardCharsets.UTF_8) : Base64.getDecoder().decode((String) base64);
        } catch (ClassCastException | IllegalArgumentException | NullPointerException e) {
            throw new Refused("The payload is not text, or not valid base64.");
        }
    }

    private static boolean isText(String mediaType) {
        String kind = mediaType.split(";")[0].strip().toLowerCase();
        return kind.startsWith("text/") || kind.equals("application/xml") || kind.endsWith("+xml");
    }

    private static String utf8(byte[] data) {
        try {
            return StandardCharsets.UTF_8.newDecoder().decode(ByteBuffer.wrap(data)).toString();
        } catch (CharacterCodingException e) {
            return null;
        }
    }

    private static String digest(byte[] data) {
        try {
            return "sha-256:" + B64U.encodeToString(MessageDigest.getInstance("SHA-256").digest(data));
        } catch (GeneralSecurityException e) {
            throw new IllegalStateException(e);
        }
    }

    // ── signatures: compact JWS, ES256, certificate in x5c ───────────────────

    private static final class Signed {
        final String party;
        final Map<String, Object> claims;

        Signed(String party, Map<String, Object> claims) {
            this.party = party;
            this.claims = claims;
        }
    }

    private String sign(String kind, Map<String, Object> claims) throws GeneralSecurityException, IOException {
        Map<String, Object> header = Map.of("alg", "ES256", "typ", kind,
                "x5c", List.of(Base64.getEncoder().encodeToString(certificate.getEncoded())));
        String signed = B64U.encodeToString(JSON.writeValueAsBytes(header)) + "." + B64U.encodeToString(JSON.writeValueAsBytes(claims));
        Signature s = Signature.getInstance("SHA256withECDSAinP1363Format");
        s.initSign(key);
        s.update(signed.getBytes(StandardCharsets.US_ASCII));
        return signed + "." + B64U.encodeToString(s.sign());
    }

    private Signed unsign(String kind, String token) {
        try {
            String[] parts = token.split("\\.", -1);
            Map<String, Object> header = JSON.readValue(Base64.getUrlDecoder().decode(parts[0]), MAP);
            if (parts.length != 3 || !"ES256".equals(header.get("alg")) || !kind.equals(header.get("typ"))
                    || header.containsKey("crit")) {
                throw new Refused("The " + kind + " signature is malformed.");
            }
            CertificateFactory x509 = CertificateFactory.getInstance("X.509");
            X509Certificate signer = (X509Certificate) x509.generateCertificate(new ByteArrayInputStream(
                    Base64.getDecoder().decode((String) ((List<?>) header.get("x5c")).get(0))));
            PKIXParameters rules = new PKIXParameters(Set.of(new TrustAnchor(root, null)));
            rules.setRevocationEnabled(false);          // the hub keeps its own list, read below
            CertPathValidator.getInstance("PKIX").validate(x509.generateCertPath(List.of(signer)), rules);
            if (revoked(signer)) {
                throw new Refused("The signer's certificate has been revoked.");
            }
            Signature s = Signature.getInstance("SHA256withECDSAinP1363Format");
            s.initVerify(signer);
            s.update((parts[0] + "." + parts[1]).getBytes(StandardCharsets.US_ASCII));
            if (!s.verify(Base64.getUrlDecoder().decode(parts[2]))) {
                throw new Refused("The " + kind + " signature does not match.");
            }
            return new Signed(party(signer), JSON.readValue(Base64.getUrlDecoder().decode(parts[1]), MAP));
        } catch (GeneralSecurityException | IOException | RuntimeException e) {
            if (e instanceof Refused) {
                throw (Refused) e;
            }
            throw new Refused("The " + kind + " signature is not valid: " + e.getMessage());
        }
    }

    private static String party(X509Certificate signer) throws GeneralSecurityException {
        List<String> names = new ArrayList<>();
        for (List<?> san : signer.getSubjectAlternativeNames()) {
            if (san.get(1) instanceof String && ((String) san.get(1)).startsWith(PARTY)) {
                names.add(((String) san.get(1)).substring(PARTY.length()));
            }
        }
        if (names.size() != 1) {
            throw new Refused("The signer's certificate does not name a party.");
        }
        return names.get(0);
    }

    /** The hub's list, next to the party folders. Without it (a copied folder) revocation is not checked. */
    private boolean revoked(X509Certificate signer) throws IOException {
        Path list = folder.resolveSibling("parties.json");
        if (!Files.exists(list)) {
            return false;
        }
        Object serials = JSON.readValue(Files.readAllBytes(list), MAP).get("revoked");
        String serial = signer.getSerialNumber().toString(16).toUpperCase();
        return serials instanceof List && ((List<?>) serials).contains(serial);
    }
}
