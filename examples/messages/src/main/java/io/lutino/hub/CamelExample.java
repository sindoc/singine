package io.lutino.hub;

import org.apache.camel.Exchange;
import org.apache.camel.ProducerTemplate;
import org.apache.camel.builder.RouteBuilder;
import org.apache.camel.impl.DefaultCamelContext;
import org.apache.camel.support.processor.idempotent.MemoryIdempotentRepository;

import java.util.Map;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;

/**
 * Camel as a party of the Decision Hub: sends silkpage one request, then waits for one message.
 *
 * <pre>CamelExample PARTY-FOLDER SINGINE-URL SILKPAGE-INBOX-URL TOPIC-ID [PORT]</pre>
 */
public final class CamelExample {
    private CamelExample() { }

    public static void main(String[] args) throws Exception {
        HubMessage hub = new HubMessage(args[0]);
        String singine = args[1], silkpage = args[2], topic = args[3];
        String port = args.length > 4 ? args[4] : "8460";
        CountDownLatch arrived = new CountDownLatch(1);

        try (DefaultCamelContext camel = new DefaultCamelContext()) {
            camel.addRoutes(new RouteBuilder() {
                @Override
                public void configure() {
                    onException(HubMessage.Refused.class).handled(true)
                            .log("refused: ${exception.message}")
                            .setHeader(Exchange.HTTP_RESPONSE_CODE, constant(403))
                            .setHeader(Exchange.CONTENT_TYPE, constant("text/plain"))
                            .setBody(simple("${exception.message}"));

                    // in: a hub message becomes headers Hub-* and the payload as body
                    from("jetty:http://127.0.0.1:" + port + "/inbox?httpMethodRestrict=POST").routeId("hub.inbox")
                            .process(e -> {
                                Map<String, Object> m = hub.receive(e.getMessage().getBody(String.class));
                                e.getMessage().removeHeaders("*");
                                e.getMessage().setBody(m.remove("payload"));
                                m.forEach((k, v) -> e.getMessage().setHeader("Hub-" + k, v));
                                e.getMessage().setHeader(Exchange.CONTENT_TYPE, m.get("datacontenttype"));
                            })
                            .idempotentConsumer(simple("${header.Hub-source}|${header.Hub-id}"),
                                    MemoryIdempotentRepository.memoryIdempotentRepository())
                                .to("direct:decide")
                            .end()
                            .removeHeaders("*")
                            .setHeader(Exchange.HTTP_RESPONSE_CODE, constant(201))
                            .setHeader(Exchange.CONTENT_TYPE, constant("application/json"))
                            .setBody(constant("{}"));

                    // your own steps go here
                    from("direct:decide").routeId("hub.decide")
                            .log("received ${header.Hub-type} from ${header.Hub-source}, "
                                    + "authority ${header.Hub-authority[authority]}: ${bodyAs(String)}")
                            .process(e -> arrived.countDown());

                    // out: body and headers Hub-to, Hub-topic, Hub-type, Content-Type become a signed message
                    from("direct:hub.outbox").routeId("hub.outbox")
                            .process(e -> e.getMessage().setBody(hub.post(silkpage, HubMessage.MEDIA_TYPE, hub.pack(singine,
                                    e.getMessage().getHeader("Hub-to", String.class),
                                    e.getMessage().getHeader("Hub-type", String.class),
                                    e.getMessage().getHeader("Hub-topic", String.class),
                                    e.getMessage().getBody(byte[].class),
                                    e.getMessage().getHeader(Exchange.CONTENT_TYPE, String.class),
                                    e.getMessage().getHeader("Hub-correlationid", String.class)))))
                            .log("sent: ${body}");
                }
            });
            camel.start();
            try (ProducerTemplate send = camel.createProducerTemplate()) {
                send.sendBodyAndHeaders("direct:hub.outbox", "<request><question>Archive the site? \u00e9</question></request>",
                        Map.of("Hub-to", "silkpage", "Hub-type", "io.lutino.decision.requested", "Hub-topic", topic,
                                Exchange.CONTENT_TYPE, "application/xml"));
            }
            System.out.println("listening on http://127.0.0.1:" + port + "/inbox");
            System.out.println(arrived.await(120, TimeUnit.SECONDS) ? "done" : "nothing arrived in two minutes");
        }
    }
}
