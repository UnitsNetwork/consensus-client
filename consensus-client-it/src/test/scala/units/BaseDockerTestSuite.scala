package units

import com.wavesplatform.account.AddressScheme
import com.wavesplatform.api.LoggingBackend
import com.wavesplatform.common.state.ByteStr
import com.wavesplatform.common.utils.EitherExt2.explicitGet
import com.wavesplatform.utils.ScorexLogging
import monix.execution.atomic.AtomicBoolean
import org.scalactic.source.Position
import org.scalatest.freespec.AnyFreeSpec
import org.scalatest.matchers.should.Matchers
import org.scalatest.{BeforeAndAfterAll, EitherValues, OptionValues}
import org.web3j.protocol.core.DefaultBlockParameterName
import sttp.client3.{HttpClientSyncBackend, Identity, SttpBackend}
import units.client.HttpChainContractClient
import units.client.contract.HasConsensusLayerDappTxHelpers
import units.client.engine.model.BlockNumber
import units.docker.*
import units.docker.WavesNodeContainer.generateWavesGenesisConfig
import units.el.{NativeBridgeClient, StandardBridgeClient}
import units.eth.{EthAddress, Gwei}
import units.test.{CustomMatchers, IntegrationTestEventually, TestEnvironment}

import java.nio.channels.FileChannel
import java.nio.file.{Files, Path, StandardOpenOption}
import scala.annotation.tailrec
import scala.sys.process.{Process, ProcessLogger}

trait BaseDockerTestSuite
    extends AnyFreeSpec
    with ScorexLogging
    with BeforeAndAfterAll
    with Matchers
    with CustomMatchers
    with EitherValues
    with OptionValues
    with ReportingTestName
    with IntegrationTestEventually
    with Accounts
    with TestDefaults
    with HasConsensusLayerDappTxHelpers
    with Web3JHelpers {
  BaseDockerTestSuite.init()

  override val currentHitSource: ByteStr = ByteStr.empty
  protected val elBlockDelayInSeconds    = 2
  protected val rewardAmount: Gwei       = Gwei.ofRawGwei(2_000_000_000L)

  protected lazy val network = Networks.network

  protected lazy val wavesGenesisConfigPath = generateWavesGenesisConfig()

  protected implicit val httpClientBackend: SttpBackend[Identity, Any] = new LoggingBackend(HttpClientSyncBackend())

  /*
   * ipForNode(1) -> Ryuk
   * ipForNode(2) -> ec1
   * ipForNode(3) -> waves1
   */

  protected lazy val ec1: EcContainer = new OpGethContainer(network, 1, Networks.ipForNode(2))

  protected lazy val waves1: WavesNodeContainer = new WavesNodeContainer(
    network = network,
    number = 1,
    ip = Networks.ipForNode(3),
    baseSeed = "devnet-1",
    chainContractAddress = chainContractAddress,
    ecEngineApiUrl = ec1.engineApiDockerUrl,
    genesisConfigPath = wavesGenesisConfigPath
  )

  protected lazy val chainContract  = new HttpChainContractClient(waves1.api, chainContractAddress)
  protected lazy val nativeBridge   = new NativeBridgeClient(ec1.web3j, NativeBridgeAddress)
  protected lazy val standardBridge = new StandardBridgeClient(ec1.web3j, StandardBridgeAddress, elRichAccount2)

  protected def startNodes(): Unit = {
    ec1.start()
    ec1.logPorts()

    waves1.start()
    waves1.waitReady()
    waves1.logPorts()
  }

  protected def stopNodes(): Unit = {
    waves1.stop()
    ec1.stop()
  }

  protected def setupChain(): Unit = {
    step("Approve chain on registry and set chain contract script")
    waves1.api.broadcastAllAndWait(ChainRegistry.approve(), ChainContract.setScript())

    step("Setup chain contract")
    val genesisBlock = ec1.engineApi.getBlockByNumber(BlockNumber.Number(0)).explicitGet().getOrElse(fail("No EL genesis block"))
    waves1.api.broadcastAndWait(
      ChainContract.setup(genesisBlock, rewardAmount.amount.longValue(), None, 0, elBlockDelayInSeconds, invoker = chainContractAccount)
    )
    log.info(s"Native token id: ${chainContract.nativeTokenId}")

    step("EL miner #1 join")
    val joinMiner1Result = waves1.api.broadcastAndWait(
      ChainContract.join(
        minerAccount = miner11Account,
        elRewardAddress = miner11RewardAddress
      )
    )

    val epoch1Number = joinMiner1Result.height + 1
    step(s"Wait for #$epoch1Number epoch")
    waves1.api.waitForHeight(epoch1Number)
  }

  private def waitForContract(address: EthAddress)(implicit pos: Position): Unit = eventually {
    ec1.web3j.ethGetCode(address.toString, DefaultBlockParameterName.LATEST).send().getCode shouldNot be("0x")
  }

  protected def deployContractsAndActivateTransferFeatures(): Unit = {
    deploySolidityContracts()

    step("Enable token transfers and strict C2E transfers")
    val activationEpoch = waves1.api.height() + 1
    waves1.api.broadcastAllAndWait(
      ChainContract.enableTokenTransfersWithWaves(StandardBridgeAddress, WWavesAddress, activationEpoch),
      ChainContract.enableStrictTransfers(activationEpoch.toInt)
    )

    step("Wait for features activation")
    waves1.api.waitForHeight(activationEpoch)
  }

  protected def deploySolidityContracts(): Unit = {
    // op-geth starts indexing transactions only after the first post-genesis block.
    step("Wait for op-geth to finish transaction indexing")
    eventually {
      val height = ec1.web3j.ethBlockNumber().send()
      height.hasError shouldBe false
      height.getBlockNumber.signum() shouldBe 1

      val syncing = ec1.web3j.ethSyncing().send()
      syncing.hasError shouldBe false
      syncing.isSyncing shouldBe false
    }

    step("Deploy contracts on EL")
    val exitCode = BaseDockerTestSuite.withForgeLock {
      // Every suite deploys to a fresh chain, so a previous broadcast for this chain id is never worth resuming. Newer forge versions refuse to
      // --broadcast over an unfinished one, which makes a single failed deployment fail every suite after it.
      BaseDockerTestSuite.deleteRecursively(TestEnvironment.ContractsDir.toPath.resolve(s"broadcast/IT.s.sol/${EcContainer.ChainId}"))

      def runForge(mode: String): Int = Process(
        s"forge script -vvvvv scripts/IT.s.sol:IT --private-key $elRichAccount1PrivateKey --fork-url http://localhost:${ec1.rpcPort} $mode",
        TestEnvironment.ContractsDir,
        "CHAIN_ID" -> EcContainer.ChainId.toString
      ).!(ProcessLogger(out => log.info(out), err => log.error(err)))

      // op-geth answers eth_getTransactionReceipt with "transaction indexing is in progress" until it indexes a new block, and forge gives up
      // after a few retries within milliseconds. The transactions are already sent by then, so --resume picks up the same broadcast and polls
      // their receipts again, keeping the contract addresses the tests expect.
      @tailrec def loop(mode: String, resumesLeft: Int): Int = {
        val r = runForge(mode)
        if (r == 0 || resumesLeft == 0) r
        else {
          log.warn(s"forge script exited with $r, resuming ($resumesLeft attempts left)")
          Thread.sleep(2000)
          loop("--resume", resumesLeft - 1)
        }
      }

      loop("--broadcast", resumesLeft = 3)
    }
    withClue("forge script exit code:")(exitCode shouldBe 0)

    waitForContract(StandardBridgeAddress)
    waitForContract(WWavesAddress)
    waitForContract(TErc20Address)
  }

  override protected def step(text: String): Unit = {
    super.step(text)
    waves1.api.print(text)
    // ec1.web3j // Hove no idea how to do this
  }

  override def beforeAll(): Unit = {
    super.beforeAll()
    log.debug(s"Docker network name: ${network.getName}, id: ${network.getId}") // Force create network

    startNodes()
    setupChain()
  }

  override protected def afterAll(): Unit = {
    httpClientBackend.close()

    stopNodes()
    network.close()
    super.afterAll()
  }
}

object BaseDockerTestSuite {
  private val initialized = AtomicBoolean(false)

  private val ForgeLockFile = Path.of(System.getProperty("java.io.tmpdir"), "consensus-client-it-forge.lock")

  /** forge script keeps its broadcast state per script and chain id in the shared contracts cache directory and refuses to run while another process
    * modifies it. Suites run in parallel JVMs with the same chain id, so deployments are serialized with an OS-level file lock.
    */
  def withForgeLock[A](f: => A): A = {
    val channel = FileChannel.open(ForgeLockFile, StandardOpenOption.CREATE, StandardOpenOption.WRITE)
    try {
      val lock = channel.lock()
      try f
      finally lock.release()
    } finally channel.close()
  }

  def deleteRecursively(dir: Path): Unit =
    if (Files.exists(dir)) {
      val walk = Files.walk(dir)
      try walk.sorted(java.util.Comparator.reverseOrder()).forEach(p => Files.delete(p))
      finally walk.close()
    }

  def init(): Unit =
    if (initialized.compareAndSet(expect = false, update = true))
      AddressScheme.current = new AddressScheme {
        override val chainId: Byte = 'D'.toByte
      }
}
