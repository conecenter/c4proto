package ee.cone.c4gate_devel

import com.typesafe.scalalogging.LazyLogging
import okio.ByteString

import scala.annotation.tailrec
import scala.concurrent.{Await, Future, Promise}
import ee.cone.c4actor._
import ee.cone.c4assemble.{C4UUID, Single}
import ee.cone.c4di.{c4, provide}
import ee.cone.c4gate_devel.TxGroupProtocol._
import ee.cone.c4proto.{Id, ProtoAdapter, protocol}

import java.nio.charset.StandardCharsets.UTF_8
import java.nio.file.{Files, Path, Paths}
import scala.collection.immutable.Queue
import scala.concurrent.duration.Duration
import scala.jdk.CollectionConverters.IterableHasAsScala

@protocol("TxGroupApp") object TxGroupProtocol {
  case class N_TxGroup(
    @Id(0x0011) srcId: String, // dummy
    @Id(0x0080) txs: List[N_Tx]
  )
  case class N_Tx(
    @Id(0x0081) resource: String,
    @Id(0x0082) data: ByteString,
  )
}

object TxGroup {
  def bucketPostfix: String = "txg"
  def splitter: String = "-"
  // all tx groups live in one logs bucket (may be named differently per storage), under "<txLogName>.txg/"
  // in practice the name is the same everywhere (cio relies on it, see micro/cio/incidents.py);
  // the env also marks the bucket for S3Manager to route it to the logs storage (C4S3_LOGS_CONF_DIR)
  def logsBucketEnvKey: String = "C4S3_LOGS_BUCKET"
  def dir(txLogName: String): String = s"$txLogName.$bucketPostfix/"
}

@c4("TopicToS3App") final class TopicToS3(
  execution: Execution, snapshotUtil: SnapshotUtil, config: Config,
  s3: S3Manager, s3L: S3Lister, currentTxLogName: CurrentTxLogName, consuming: Consuming,
  adapter: ProtoAdapter[N_TxGroup],
  // consumerBeginningOffset: ConsumerBeginningOffset -- does not work, LOBroker fails later
) extends LazyLogging {
  private val keepPeriod = 1000 * 3600 * config.get("C4REPLAY_KEEP_HOURS").toInt //72
  import TxGroup._
  private lazy val logsBucket: String = config.get(logsBucketEnvKey)
  private def path(name: String): String = s"/$logsBucket/${dir(currentTxLogName.value)}$name"
  private def getSaved: List[(String,String)] =
    execution.aWait(s3L.listPrefix(logsBucket, dir(currentTxLogName.value))(_)).toList.flatten
  private def targetGroupVolume: Long = 1_000_000_000L //1_000_000L
  @tailrec private def iteration(consumer: Consumer, wasTaken: Queue[RawEvent], wasSize: Long, time: Long): Unit = {
    val events = consumer.poll()
    val taken = wasTaken.enqueueAll(events)
    val size = wasSize + events.map(_.data.size).sum
    //logger.warn(s"here ${taken.size} $size ${System.nanoTime - time}")
    if(taken.isEmpty) iteration(consumer, taken, size, System.nanoTime)
    else if(size > targetGroupVolume || System.nanoTime - time > 1_000_000_000L * 60L){
      val rangeName = s"${taken.head.srcId}$splitter${taken.last.srcId}"
      s3.put(path(rangeName), adapter.encode(N_TxGroup("", taken.toList.map(ev =>
        N_Tx(snapshotUtil.getName("snapshot_txs", ev.srcId, ev.data.toByteArray, ev.headers), ev.data)
      ))))
      logger.info(s"saved $rangeName")
      iteration(consumer, Queue.empty, 0, System.nanoTime)
    } else iteration(consumer, taken, size, time)
  }
  private object Saver extends Executable {
    def run(): Unit = {
      val nextOffsets = getSaved.map { case (nm, _) => nm.split(splitter)(1) } // java.lang.Long.parseLong(???,16)
      val offset = if (nextOffsets.isEmpty) consuming.process("0" * OffsetHexSize(), _.endOffset) else nextOffsets.max //OffsetHex(???)
      // ? what will happen if old txg exists, but old inbox records are purged ?
      consuming.process(offset, consumer => iteration(consumer, Queue.empty, 0, System.nanoTime))
    }
  }
  @tailrec private def purgeIteration(): Unit = {
    val items = getSaved.map{ case (nm,tmStr) => (nm, s3L.parseTime(tmStr)) }
    val maxTm = items.map{ case (_,tm) => tm }.maxOption
    val toDel = items.collect{ case (nm,tm) if maxTm.get-tm > keepPeriod => path(nm) }
    logger.info(s"purger: items ${items.size}, maxTm $maxTm, toDel ${toDel.size}")
    execution.fatal(implicit ec => Future.sequence(toDel.map(r => s3.delete(r))))
    Thread.sleep(1000 * 60)
    purgeIteration()
  }
  private object Purger extends Executable {
    def run(): Unit = purgeIteration()
  }
  @provide def executables: Seq[Executable] = Seq(Saver, Purger)
}

@c4("ExtractTxApp") final class ExtractTx(
  config: Config, listConfig: ListConfig, adapter: ProtoAdapter[N_TxGroup], snapshotUtil: SnapshotUtil, s3: KubeS3Reader,
  tmpRes: Promise[Path] = Promise(),
) extends Executable with Early with FileConsumerDir with LazyLogging {
  import TxGroup._
  private def toBytes(lines: Iterable[String]): Array[Byte] = lines.mkString("\n").getBytes(UTF_8)
  private def write(path: Path, data: Array[Byte]): Unit = {
    Files.createDirectories(path.getParent)
    Files.write(path, data)
  }
  private def extract(): Path = {
    val kubeContext: String = config.get("C4REPLAY_KUBE_CONTEXT")
    val topicPrefix: String = config.get("C4REPLAY_TOPIC_PREFIX")
    val snapshot: String = config.get("C4REPLAY_SNAPSHOT")
    val replayUntil: String = config.get("C4REPLAY_UNTIL")
    val uuid = C4UUID.nameUUIDFromBytes(toBytes(Seq(kubeContext,topicPrefix,snapshot,replayUntil)))
    val tmp = Paths.get(s"/tmp/$uuid")
    logger.info(s"extracting $tmp")
    val txListPath =  tmp.resolve("snapshot_tx_list")
    if(Files.notExists(txListPath)){
      val snapshotPf = s"snapshots/$snapshot"
      write(tmp.resolve("snapshot_name"), snapshotPf.getBytes(UTF_8))
      val data = Single(s3.list(kubeContext, "def", s"$topicPrefix.snapshots", "").collect{ case(k,get) if k==snapshot => get() })
      write(tmp.resolve(snapshotPf), data)
      //
      val snapshotN = snapshot.split(splitter).head
      val txQ = new java.util.ArrayList[String]
      for((group,get) <- s3.list(kubeContext, "logs", config.get(logsBucketEnvKey), dir(topicPrefix))){
        val Array(fromN,toN) = group.split(splitter)
        if(snapshotN < toN && fromN < replayUntil) {
          val bytes = get()
          for(tx <- adapter.decode(bytes).txs) {
            write(tmp.resolve(tx.resource), tx.data.toByteArray)
            val offset = snapshotUtil.hashFromName(RawSnapshot(tx.resource)).get.offset
            if(snapshotN < offset && offset < replayUntil) txQ.add(tx.resource)
          }
        }
      }
      write(txListPath, toBytes(txQ.asScala))
    }
    logger.info(s"extracted $tmp")
    tmp
  }
  def run(): Unit = tmpRes.success(Single.option(listConfig.get("C4REPLAY_DIR")).fold(extract())(Paths.get(_)))
  def resolve(p: String): Path = Await.result(tmpRes.future, Duration.Inf).resolve(p)
}

@c4("ExtractTxApp") final class KubeS3Reader extends LazyLogging {
  @tailrec private def retry[T](f: ()=>Option[T]): T = f() match {
    case Some(r) => r
    case None =>
      Thread.sleep(1000)
      logger.warn(s"retry")
      retry(f)
  }
  private def runGetBytes(cmd: Seq[String]): Array[Byte] = {
    logger.info(s"running $cmd")
    val proc =  new ProcessBuilder(cmd: _*).start()
    //val res =
    proc.getInputStream.readAllBytes()
    //logger.info(s"exit code: ${proc.waitFor()} ; result bytes: ${res.length}")
    //res
  }
  private def runGetLines(cmd: Seq[String]): Array[String] = new String(runGetBytes(cmd), UTF_8).split("\n")
  // alias is c4s3client's mc alias: def or logs; names are relative to prefix; prefix is "" or ends with "/"
  def list(kubeContext: String, alias: String, bucket: String, prefix: String): List[(String,()=>Array[Byte])] = {
    val kc = Seq("kubectl", "--context", kubeContext)
    val mc = kc ++ Seq("exec", "svc/c4s3client", "--", "/tools/mc")
    //
    val path = s"$alias/$bucket/$prefix"
    runGetLines(mc ++ Seq("ls","--json",path)).toList.map{ line =>
      val obj = ujson.read(line)
      val name =  obj("key").str
      val size =  obj("size").num.toInt
      (name, ()=>retry(()=>Option(runGetBytes(mc ++ Seq("cat",s"$path$name"))).filter(_.length==size)))
    }.sortBy(_._1)
  }
}
